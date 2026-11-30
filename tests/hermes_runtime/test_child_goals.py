"""A Bot Mode assignment crosses durable role Goals and resumes its exact worker."""

import asyncio
import json
from collections import deque
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from hermes_runtime.adapters.goal_turn import _GoalJudgment
from hermes_runtime.sessions import HOME_SESSION_ID
from tests.hermes_runtime.test_external_wait_timer import _isolated_tick
from tests.hermes_runtime.test_main_cron_wake import owner as gateway_owner
from tests.hermes_runtime.test_project_goal import _actor, _agent, _consume, _goal, _models, _open, _snapshot
from tests.tools.test_delegate_mail_live import _response
from tests.waiting import async_wait_until
from tools.delegate_project_store import ProjectStore

pytest_plugins = ["tests.hermes_runtime.test_main_schedule_tools"]

STAGES = ("Intake", "Lookup", "Verify", "Confirm")
CRITERIA = {
    "Intake": "Record the appointment requirements",
    "Lookup": "Find the existing request reference",
    "Verify": "Verify the request matches the appointment requirements",
    "Confirm": "Return the confirmed appointment for the verified request",
}
APPOINTMENT = "Confirm the appointment"
UNAVAILABLE = "No suitable slots are available."


def _offline_delegation_config(home):
    config = home / "config.yaml"
    config.write_text(config.read_text() + "delegation:\n  worktree_isolation: false\n"
                      "model:\n  default: gpt-4.1\n  provider: custom\n  base_url: http://127.0.0.1:9/v1\n  api_key: inert\n"
                      "platform_toolsets:\n  agentready: [delegation, cronjob]\n")

def _report_values(evidence):
    return {identity: json.loads(item["value"])["summary"]
            for identity, item in evidence.items() if item["kind"] == "worker report"}


def _delegate_actions(payload):
    tool = next(tool["function"] for tool in payload["tools"] if tool["function"]["name"] == "delegate_task")
    return set(tool["parameters"]["properties"]["action"]["enum"])


def _as_goal(op, **fields):
    return _response(args={"action": "project_goal", "op": op, **fields})


def _spawn(key, goal, *, background=False):
    return _response(args={"action": "spawn", "background": background,
                           "tasks": [{"project": key, "goal": goal}]})


def _child_actor(db, coordinator, parent_goal):
    from hermes_runtime.adapters.goal_turn import GoalSegment

    return SimpleNamespace(session_id=coordinator["session_id"], _session_db=db,
                           _project_goal_segment=GoalSegment("role-assignment", True,
                               parent_goal_id=parent_goal, orchestrator_id=coordinator["subagent_id"]))


def _pending_event(db, match):
    row = db._read_one(
        """SELECT a.event_json FROM async_delegations a LEFT JOIN delegation_mail m ON m.message_id=a.delegation_id
           WHERE a.delivery_state='pending' AND a.event_json IS NOT NULL AND (
               json_extract(m.origin_json, '$.child_goal_event.event_id')=? OR a.delegation_id=?)
           ORDER BY a.dispatched_at LIMIT 1""", (match, match),
    )
    return json.loads(row[0]) if row else None


@pytest.mark.asyncio
@pytest.mark.parametrize("return_path", ["timer", "mail"])
async def test_role_goals_resume_the_same_worker_after_restart(main_home, monkeypatch, return_path):
    from cron.executions import latest_execution
    from cron.jobs import get_job
    from gateway.session_contract import SessionRef
    from gateway.session_controls import AuthorityConnection
    from hermes_runtime.adapters.goal_turn import recover
    from hermes_state_runtime import list_session_admissions
    from hermes_runtime.adapters.state import main_gateway_origin
    from hermes_runtime.standalone.events import admit_cron
    from tools.approval_context import reset_current_session_key, set_current_session_key
    from tools.delegate_mail import mail_action
    from tools.delegate_project_recovery import publish_recovery_wakeups

    home, db = main_home
    _offline_delegation_config(home)
    monkeypatch.setattr("agent.prompt_builder._probe_remote_backend", lambda *_: "Linux Docker fixture")
    monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")
    runner, authority = await gateway_owner(home, db, monkeypatch, "child-goals")
    connection = AuthorityConnection(authority, SimpleNamespace(write=lambda _frame: True), {
        "user_id": "fixture-panel", "provider": "local", "profile_id": str(home),
        "instance_id": "child-goals", "native_bootstrap": True,
    })
    mounted = await connection.dispatch({"id": 1, "method": "session.resume",
        "params": {"session_id": HOME_SESSION_ID, "display_projection": True}})
    assert "error" not in mounted, mounted

    main_steps = iter(("open", "spawn", "ack", "aggregate", "final"))
    coordinator_steps = deque((stage, op) for stage in STAGES for op in ("open", "spawn", "handoff"))
    coordinator_steps.extend(
        ("Confirm", op) for op in ("timer", "reject-old-evidence", "no-change", "verify", "aggregate")
    )
    calls, outputs, ids = [], [], {}
    checks, reports = [], {"Intake": "Appointment requirements recorded."}
    old_tool_id = "proof-from-prior-turn"
    deadline = (datetime.now(UTC) + timedelta(days=3)).isoformat()

    def verify(goals):
        return {pid: _GoalJudgment(evidence=tuple(ref for ref, report in _report_values(candidate["evidence"]).items()
                                                if report == reports.get(candidate["contract"]["outcome"])))
                for pid, candidate in goals.items()}

    def saved_report(agent, stage):
        saved = _snapshot(agent, ids[stage])
        assert saved["status"] == "done"
        [reference] = saved["final_evidence"]
        report = _report_values(saved["evidence"])[reference]
        assert report == reports[stage]
        return report

    def coordinator_response(agent, result):
        assert agent._project_goal_segment.parent_goal_id == ids["main"]
        stage, op = coordinator_steps.popleft()
        if op == "no-change":
            assert result["error"] == "No matching tool evidence was produced in this turn"
            return _response(UNAVAILABLE)
        assert "error" not in result, result
        if op == "open":
            if stage != "Intake":
                saved_report(agent, STAGES[STAGES.index(stage) - 1])
            return _as_goal("open", goal=stage, verification=CRITERIA[stage], slot=STAGES.index(stage) + 1)
        if op == "spawn":
            ids[stage] = result["project_id"]
            # Use the recorded upstream result when forming the next dispatch.
            context = f" for {saved_report(agent, 'Lookup')}" if stage in ("Verify", "Confirm") else ""
            return _spawn(stage, stage + context)
        if stage == "Confirm" and op == "handoff":
            ids["executor_session"] = result["projects"][0]["session_id"]
            return _response(args={"action": "external_wait", "op": "open", "project_id": ids["Confirm"],
                "mode": "resume_child", "reply_criterion": "A matching slot is available", "deadline": deadline,
                "return_path": "timer", "schedule": "every 15m", "prompt": "Check availability for the saved request"})
        if op == "timer":
            ids["timer"] = result["job_id"]
            return _response(UNAVAILABLE)
        if op == "reject-old-evidence":
            assert old_tool_id in agent._project_goal_segment.history_tool_results
            return _as_goal("checkpoint", project_id=ids["Confirm"], evidence_tool_call_id=old_tool_id)
        if op == "aggregate":
            reports[APPOINTMENT] = saved_report(agent, "Confirm")
            return _response(reports[APPOINTMENT])
        return _response("Stage recorded.")

    def worker_response(agent, messages):
        stage = db._read_one("SELECT project_key FROM delegated_projects WHERE subagent_id=?",
                             (agent._persistent_project_id,))[0]
        if stage == "Lookup":
            reports[stage] = f"Request {agent.session_id}"
        if stage in ("Verify", "Confirm"):
            assert reports["Lookup"] in json.dumps(messages)
        if stage == "Verify":
            reports[stage] = f"{reports['Lookup']} matches the requirements."
        if stage != "Confirm":
            return _response(reports[stage])
        checks.append(agent.session_id)
        if len(checks) == 1:
            return _response(UNAVAILABLE)
        source = "A matching slot is available" if return_path == "mail" and len(checks) == 3 else "Check availability for the saved request"
        assert source in messages[-1]["content"]
        if len(checks) == 2:
            return _response(UNAVAILABLE)
        reports[stage] = f"Appointment confirmed for {reports['Lookup']}."
        return _response(reports[stage])

    def model(agent, payload, *_args, **_kwargs):
        messages = payload["messages"]
        result = json.loads(messages[-1]["content"]) if messages[-1]["role"] == "tool" else {}
        if agent.session_id != HOME_SESSION_ID:
            if agent._delegate_role == "orchestrator":
                assert {"project_goal", "external_wait"} <= _delegate_actions(payload)
                return coordinator_response(agent, result)
            return worker_response(agent, messages)
        assert "error" not in result, result
        assert {"project_goal", "external_wait"} <= _delegate_actions(payload)
        step = next(main_steps)
        calls.append(step)
        if step == "open":
            return _as_goal("open", goal=APPOINTMENT, verification="Confirmation includes the verified request reference")
        if step == "spawn":
            ids["main"] = result["project_id"]
            return _spawn("appointment", "Coordinate the appointment request", background=True)
        if step == "ack":
            ids["coordinator"] = result["projects"][0]["subagent_id"]
            ids["first_input"] = result["projects"][0]["message_id"]
            return _response("Принято.")
        if step == "aggregate":
            assert reports[APPOINTMENT] in json.dumps(messages)
            return _as_goal("checkpoint", project_id=ids["main"], deliverable=reports[APPOINTMENT])
        return _response(reports[APPOINTMENT])

    async def execute(event, *_args):
        token = set_current_session_key(main_gateway_origin()["session_key"])
        agent = _agent(db)
        try:
            result = await asyncio.to_thread(agent.run_conversation, event.text)
            outputs.append(result["final_response"])
            return result["final_response"]
        finally:
            agent.close()
            reset_current_session_key(token)

    _models(monkeypatch, model, verify)
    monkeypatch.setattr(runner, "_handle_message_with_agent", execute)
    submitted = await connection.dispatch({"id": 2, "method": "prompt.submit", "params": {
        "session_id": HOME_SESSION_ID, "submission_id": "confirm-appointment", "text": APPOINTMENT}})
    assert "error" not in submitted, submitted
    await authority._drain(SessionRef(str(home), HOME_SESSION_ID))

    async def consume(match):
        event = await async_wait_until(lambda: _pending_event(db, match), what=match)
        before = list_session_admissions(db, session_id=HOME_SESSION_ID, pending_only=False)
        await _consume(runner, authority, home, event)
        if event.get("agent_message") or event.get("mail_project_message_id"):
            assert list_session_admissions(db, session_id=HOME_SESSION_ID, pending_only=False) == before

    await async_wait_until(
        lambda: db._read_one(
            "SELECT 1 FROM async_delegations WHERE delegation_id=? AND delivery_state='suppressed'",
            (ids["first_input"],),
        ),
        what="the waiting orchestrator's intermediate receipt settles without main admission",
    )
    assert _pending_event(db, ids["first_input"]) is None
    await async_wait_until(lambda: ids.get("timer"), what="native coordinator handoffs through confirmation")
    with ProjectStore(_actor(db)) as store:
        child_owner = _child_actor(db, store.get(ids["coordinator"]), ids["main"])
    await async_wait_until(lambda: _snapshot(child_owner, ids["Confirm"])["status"] == "waiting",
                           what="durably bound confirmation wait")
    assert calls == ["open", "spawn", "ack"]
    assert checks == [ids["executor_session"]]
    assert _snapshot(_actor(db), ids["main"])["status"] == "running"

    # A result in the orchestrator's prior transcript cannot prove a new checkpoint.
    db.append_message(child_owner.session_id, "assistant", None, tool_calls=[{
        "id": old_tool_id, "type": "function", "function": {"name": "terminal", "arguments": "{}"},
    }])
    db.append_message(child_owner.session_id, "tool", "Unrelated historical output", tool_name="terminal", tool_call_id=old_tool_id)

    async def consume_worker_result():
        def pending_result():
            row = db._read_one(
                """SELECT m.message_id FROM delegation_mail m
                   JOIN async_delegations a ON a.delegation_id=m.message_id
                   WHERE m.kind='result' AND m.delivered_at IS NULL
                     AND m.target_session_id=? AND a.delivery_state='pending'
                   ORDER BY m.rowid LIMIT 1""",
                (child_owner.session_id,),
            )
            return row[0] if row else None

        mail_id = await async_wait_until(pending_result, what="worker result mail to orchestrator")
        await consume(mail_id)
        await async_wait_until(
            lambda: db._read_one("SELECT delivered_at FROM delegation_mail WHERE message_id=?", (mail_id,))[0] is not None
            and not db._read_one(
                "SELECT 1 FROM delegated_project_messages WHERE subagent_id=? AND state IN ('pending','running')",
                (ids["coordinator"],),
            ),
            what="the orchestrator reconciles the completed check",
        )

    job_id = ids["timer"]
    _isolated_tick(monkeypatch, job_id)
    first = latest_execution(job_id)["id"]
    # Both discovery and dispatch use the same durable mail after a gateway restart.
    runner, authority = await gateway_owner(home, db, monkeypatch, "child-goals-restarted")
    monkeypatch.setattr(runner, "_handle_message_with_agent", execute)
    recover()
    publish_recovery_wakeups()
    assert get_job(job_id)["last_status"] == "admitted"
    first_event = f"{job_id}:{first}"
    await consume(first_event)
    await async_wait_until(lambda: len(checks) == 2, what="the saved worker handles the timer")
    await consume_worker_result()
    assert admit_cron(get_job(job_id), execution_id=first)[0]
    assert checks == [ids["executor_session"]] * 2
    assert calls == ["open", "spawn", "ack"]

    if return_path == "timer":
        _isolated_tick(monkeypatch, job_id)
        await consume(f"{job_id}:{latest_execution(job_id)['id']}")
    else:
        _goal(child_owner, "select", project_id=ids["Confirm"])
        receipt = mail_action(child_owner, "message", ids["executor_session"], "A matching slot is available", "slot-open")
        assert mail_action(child_owner, "message", ids["executor_session"], "A matching slot is available", "slot-open") == receipt
        await consume(receipt["message_id"])

    await async_wait_until(lambda: len(checks) == 3, what="the saved worker handles the second check")
    await consume_worker_result()

    def aggregate_input():
        row = db._read_one(
            """SELECT message_id FROM delegated_project_messages WHERE subagent_id=? AND
               json_extract(origin_json, '$.child_goal_event.event_id')=?""",
            (ids["coordinator"], f"{ids['Confirm']}:done"),
        )
        return row[0] if row else None

    aggregate = await async_wait_until(aggregate_input, what="the coordinator's aggregate of verified role results")
    await consume(aggregate)
    assert checks == [ids["executor_session"]] * 3
    assert calls == ["open", "spawn", "ack", "aggregate", "final"]
    assert [output for output in outputs if output] == ["Принято."]
    assert any(row["content"] == reports[APPOINTMENT] and row.get("display_kind") != "hidden"
               for row in db.get_messages(HOME_SESSION_ID))
    assert get_job(job_id) is None
    assert _snapshot(_actor(db), ids["main"])["status"] == "done"
    assert all(UNAVAILABLE not in (row["content"] or "") for row in db.get_messages(HOME_SESSION_ID))
    for stage in STAGES:
        state = _snapshot(child_owner, ids[stage])
        assert (state["status"], state["parent_goal_id"]) == ("done", ids["main"])
        assert list(_report_values(state["evidence"]).values()).count(reports[stage]) == 1


@pytest.mark.asyncio
async def test_peer_mail_wakes_only_idle_recipient_and_returns_to_running_worker(main_home, monkeypatch):
    from threading import Event

    from gateway.run import _format_gateway_process_notification
    from hermes_state_runtime import list_session_admissions
    from tools.delegate_projects import recover_projects

    home, db = main_home
    _offline_delegation_config(home)
    monkeypatch.setattr("agent.prompt_builder._probe_remote_backend", lambda *_: "Linux Docker fixture")
    runner, authority = await gateway_owner(home, db, monkeypatch, "peer-mail")
    main = _actor(db)
    with ProjectStore(main) as store:
        coordinator = store.create("coordinator", "Coordinate the work", "")
        store.enqueue(coordinator, "This orchestrator is busy on a different step", {})
        busy = store.claim(coordinator)
    db.create_session(coordinator["session_id"], source="subagent", parent_session_id=HOME_SESSION_ID,
                      model_config={"_delegate_from": HOME_SESSION_ID})
    owner = SimpleNamespace(session_id=coordinator["session_id"], _session_db=db, _delegate_depth=1,
                            _subagent_id=coordinator["subagent_id"], model="gpt-4.1", provider="custom",
                            api_key="inert", base_url="http://127.0.0.1:9/v1", api_mode="chat_completions",
                            enabled_toolsets=["delegation"])
    with ProjectStore(owner) as store:
        worker_a = store.create("sender", "Collect a detail from your peer", "")
        worker_b = store.create("receiver", "Return the missing detail", "")
        for worker in (worker_a, worker_b):
            db.create_session(worker["session_id"], source="subagent", parent_session_id=owner.session_id,
                              model_config={"_delegate_from": owner.session_id})
        sent = store.enqueue(worker_a, "Ask your peer a question", {})
    calls = []
    reply_sent = Event()

    def offline_model(agent, payload, *_args, **_kwargs):
        calls.append(agent.session_id)
        messages = payload["messages"]
        if agent.session_id == worker_a["session_id"]:
            if messages[-1]["role"] == "tool":
                assert reply_sent.wait(timeout=8), "Idle peer did not resume independently of the busy orchestrator"
            if "The saved reference is 42" in messages[-1]["content"]:
                return _response("Reference received.")
            if messages[-1]["role"] == "tool":
                return _response(args={"action": "wait", "timeout_seconds": 0})
            return _response(args={"action": "message", "subagent_id": worker_b["subagent_id"],
                                  "message": "Which saved reference should I use?", "event_id": "question"})
        assert agent.session_id == worker_b["session_id"]
        if messages[-1]["role"] == "tool":
            assert json.loads(messages[-1]["content"])["status"] == "queued"
            reply_sent.set()
            return _response("Reference sent.")
        assert "Which saved reference should I use?" in messages[-1]["content"]
        return _response(args={"action": "message", "subagent_id": worker_a["subagent_id"],
                              "message": "The saved reference is 42", "event_id": "answer"})

    async def unexpected_main(*_args):
        pytest.fail("Peer mail must not start main")

    _models(monkeypatch, offline_model, lambda goals: {})
    monkeypatch.setattr(runner, "_handle_message_with_agent", unexpected_main)
    before = list_session_admissions(authority.db, session_id=HOME_SESSION_ID, pending_only=False)
    execution = asyncio.create_task(asyncio.to_thread(recover_projects, owner, {worker_a["subagent_id"]}))
    try:
        row = await async_wait_until(lambda: db._read_one(
            "SELECT message_id FROM delegation_mail WHERE event_key='question'"), what="peer question")
        event = await async_wait_until(lambda: _pending_event(db, row[0]), what="peer notification")
        assert await runner._deliver_async_delegation_group([event, event]) is True
        assert await runner._deliver_completion_notification(_format_gateway_process_notification(event), event) is None
        [result] = await asyncio.wait_for(execution, timeout=15)
        assert result["summary"] == "Reference received."
        await async_wait_until(lambda: db._read_one(
            "SELECT 1 FROM delegated_project_messages WHERE subagent_id=? AND state='completed'", (worker_b["subagent_id"],)),
            what="idle recipient completes one turn")
    finally:
        reply_sent.set()
        await asyncio.gather(execution, return_exceptions=True)
    for event_key, recipient in (("question", worker_b), ("answer", worker_a)):
        [receipt] = db._read_all("SELECT target_session_id,delivered_at FROM delegation_mail WHERE event_key=?", (event_key,))
        assert receipt["target_session_id"] == recipient["session_id"] and receipt["delivered_at"]
    assert set(calls) == {worker_a["session_id"], worker_b["session_id"]}
    with ProjectStore(owner) as store:
        assert store.message(sent)["state"] == "completed"
    assert db._read_one("SELECT COUNT(*) FROM delegated_project_messages WHERE subagent_id=?",
                        (worker_b["subagent_id"],))[0] == 1
    assert db._read_one("SELECT state FROM delegated_project_messages WHERE message_id=?", (busy["message_id"],))[0] == "running"
    assert list_session_admissions(authority.db, session_id=HOME_SESSION_ID, pending_only=False) == before


def _bind_timer(actor, project_id):
    from tools.delegate_external_wait import dispatch

    wait = json.loads(dispatch(actor, {
        "action": "external_wait", "op": "open", "project_id": project_id, "mode": "resume_child",
        "reply_criterion": "A matching slot is available", "deadline": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
        "return_path": "timer", "schedule": "every 15m", "prompt": "Check the saved appointment",
    }))
    assert wait["success"], wait
    return wait["job_id"]


@pytest.mark.parametrize("blocked", [False, True])
def test_archive_keeps_the_executor_until_its_child_goal_is_closed(main_home, blocked):
    from tools.delegate_project_goal import close_goal
    from tools.delegate_projects import project_action

    _, db = main_home
    parent = _actor(db)
    root = _open(parent, "Complete the assignment")
    with ProjectStore(parent) as store:
        coordinator = store.create("coordinator", "Coordinate the assignment", "")
    owner = _child_actor(db, coordinator, root)
    stage = _open(owner, "Complete the assigned stage")
    with ProjectStore(owner) as store:
        worker = store.create("worker", "Execute the stage", "")
        worker_id = worker["subagent_id"]
        accepted = store.enqueue(worker, "Continue the stage", {"goal_project_id": stage})
        if blocked:
            _goal(owner, "block", project_id=stage, blocker="Waiting for stand access",
                  unblock="The stand owner grants access")
        error = f"{stage}.*{'blocked' if blocked else 'ready'}"
        with pytest.raises(ValueError, match=error):
            project_action(owner, "archive", subagent_id=worker_id)
        saved = store.get(worker_id)
        assert not saved["archived"] and not saved["paused"] and saved["session_id"] == worker["session_id"]
        assert store.message(accepted)["state"] == "pending"
        if blocked:
            assert store.claim(worker) is None
            _goal(owner, "resume", project_id=stage)
        work = store.claim(worker)
        assert work["message_id"] == accepted
        assert store.settle(worker, work, {"status": "completed", "summary": "Verified the requested result."})
        close_goal(store, stage, "done", [accepted])
        assert project_action(owner, "archive", subagent_id=worker_id)["status"] == "archived"

        another_stage = _open(owner, "A separate stage", slot=2)
        with pytest.raises(ValueError, match="Project is archived"):
            store.enqueue(worker, "Do the next stage", {"goal_project_id": another_stage})
        assert _snapshot(owner, another_stage).get("executor_id") is None


def test_child_control_and_pending_inputs_are_scoped_by_parent_and_executor(main_home):
    from cron.jobs import get_job
    from hermes_runtime.standalone.events import admit_cron
    from tools.delegate_project_goal import close_goal, dispatch, mutate_goal

    _, db = main_home
    main = _actor(db)
    first, second = _open(main, "First assignment"), _open(main, "Second assignment", slot=2)
    with ProjectStore(main) as store:
        coordinator = store.create("coordinator", "Coordinate", "")
    owner = _child_actor(db, coordinator, first)
    other = _child_actor(db, coordinator, second)
    child = _open(owner, "First role")
    finishing = _open(owner, "A role with a committed result", slot=2)
    neighbor = _open(other, "Independent role")
    assert _open(owner, "First role") == child
    assert json.loads(dispatch(other, {"action": "project_goal", "op": "cancel", "project_id": child}))["error"]
    with ProjectStore(main) as store, pytest.raises(ValueError, match="Complete the child Goals"):
        close_goal(store, first, "done")

    with ProjectStore(owner) as store:
        worker = store.create("worker", "Act on the first assignment", "")
        unrelated = store.create("other", "Other worker", "")
        origin = {"goal_project_id": child}
        identity = store.enqueue(worker, "Continue the saved step", origin, "step")
        independent = store.enqueue(unrelated, "Other step", {"goal_project_id": neighbor}, "neighbor-step")
        first_job, second_job = _bind_timer(owner, child), _bind_timer(other, neighbor)
        _goal(owner, "pause", project_id=child)
        assert store.enqueue(worker, "Retried callback", origin, "step") == identity
        assert store.claim(worker) is None
        assert not admit_cron(get_job(first_job), execution_id="held-child-occurrence")[0]
        _goal(owner, "resume", project_id=child)
        _goal(main, "pause", project_id=first)
        assert not admit_cron(get_job(first_job), execution_id="held-parent-occurrence")[0]
        assert store.claim(worker) is None
        neighbor_claim = store.claim(unrelated)
        assert neighbor_claim["message_id"] == independent
        store.release(neighbor_claim)
        _goal(main, "resume", project_id=first)
        with pytest.raises(ValueError, match="already has an executor"):
            store.enqueue(unrelated, "Misaddressed callback", origin, "wrong")
        def start_closing(goal):
            goal.update(status="closing", outcome="done", final_evidence=[])
            return goal

        mutate_goal(store, finishing, start_closing, retire_pending=True)
        assert _snapshot(owner, finishing)["status"] == "closing"
        _goal(main, "cancel", project_id=first)
        assert store.message(identity)["state"] == "cancelled"
        assert store.message(independent)["state"] == "pending"
        assert get_job(first_job) is None and get_job(second_job) is not None
    assert _snapshot(owner, child)["status"] == "cancelled"
    assert _snapshot(owner, finishing)["status"] == "done"
    assert _snapshot(other, neighbor)["status"] == "ready"


@pytest.mark.parametrize("in_active_turn", [False, True])
def test_child_wake_keeps_its_identity_until_recipient_finishes(main_home, in_active_turn):
    from agent.delegation_mail import deliver
    from hermes_runtime.adapters.goal_turn import recover
    from tools.delegate_mail_store import MailStore
    from tools.delegate_mail_work import ensure_mail_input, stage_mail_input
    from tools.delegate_project_goal import mutate_goal
    from tools.delegate_project_store import _transaction

    _, db = main_home
    main = _actor(db)
    root = _open(main, APPOINTMENT)
    with ProjectStore(main) as store:
        coordinator = store.create("coordinator", "Coordinate", "")
    owner = _child_actor(db, coordinator, root)
    owner._delegate_depth = 1
    db.create_session(owner.session_id, source="delegate", parent_session_id=HOME_SESSION_ID,
                      model_config={"_delegate_from": HOME_SESSION_ID})
    child = _open(owner, "Confirm the available slot")
    wake_id = f"{child}:1"
    step = "Inspect the appointment calendar for the verified request"
    with ProjectStore(owner) as store:
        worker = store.create("worker", "Check for a slot", "")
        actor = SimpleNamespace(_session_db=db, session_id=worker["session_id"], valid_tool_names=["delegate_task"],
                                _project_input_goal_id=child, _persistent_project_id=worker["subagent_id"])
        db.create_session(actor.session_id, source="delegate", parent_session_id=owner.session_id,
                          model_config={"_delegate_from": owner.session_id})
        initial = store.enqueue(worker, "Book the appointment", {"goal_project_id": child})
        assert store.settle(worker, store.claim(worker), {"status": "completed", "summary": UNAVAILABLE})
        def set_ready(goal):
            goal.update(status="ready", wake_sequence=1, wake_id=wake_id, wake_step=step, wake_revision=goal["revision"],
                        step_revision=goal["revision"], next_step=step)
            return goal

        mutate_goal(store, child, set_ready)
        if in_active_turn:
            store.enqueue(worker, "Continue checking the calendar", {"goal_project_id": child})
            message = store.claim(worker)
        recover()
        if in_active_turn:
            actor._delegation_id = message["message_id"]

            def flush(rows):
                row = rows[-1]
                db.append_message(actor.session_id, "user", row["content"], platform_message_id=row["message_id"],
                                  display_kind=row["display_kind"], display_metadata=row["display_metadata"])

            actor._flush_messages_to_session_db = flush
            assert deliver(actor, [{"role": "tool", "content": "Calendar checked"}])
        else:
            ensure_mail_input(owner, store, worker)
            message = store.claim(worker)
            content, metadata = stage_mail_input(actor, message, [])
            db.append_message(actor.session_id, "user", content, platform_message_id=message["message_id"],
                              display_kind="agent_message", display_metadata=metadata)
        with MailStore(actor) as mail:
            mail.acknowledge_recorded()
        assert db._read_one("SELECT delivered_at FROM delegation_mail WHERE event_key=?", ("child-goal:" + wake_id,))[0]
        for _ in range(4):
            recover()
        state = _snapshot(owner, child)
        assert (state["wake_id"], state["wake_sequence"], state["attempts_without_progress"]) == (wake_id, 1, 0)
        assert store.claim(worker) is None
        with _transaction() as conn:
            conn.execute("UPDATE delegated_project_messages SET owner_started_at=-1 WHERE message_id=?", (message["message_id"],))
        recover()
        resumed = store.claim(worker)
        assert resumed["recovering"] and resumed["message_id"] == message["message_id"] != initial
        assert store.settle(worker, resumed, {"status": "completed", "summary": UNAVAILABLE})
        for _ in range(4):
            recover()
        assert _snapshot(owner, child)["status"] == "pending"
        assert db._read_one("SELECT COUNT(*) FROM delegation_mail WHERE event_key LIKE ?", ("child-goal:" + child + ":%",))[0] == 1


@pytest.mark.parametrize("claimed", [False, True])
def test_child_timer_replaced_after_queuing_cannot_start_the_worker(main_home, claimed):
    from cron.jobs import get_job
    from hermes_runtime.standalone.events import admit_cron
    from tools.delegate_mail_work import MailboxDeferred, ensure_mail_input, stage_mail_input
    from tools.delegate_project_goal import close_wait, set_goal_paused

    _, db = main_home
    main = _actor(db)
    root = _open(main, APPOINTMENT)
    with ProjectStore(main) as store:
        coordinator = store.create("coordinator", "Coordinate", "")
    owner = _child_actor(db, coordinator, root)
    owner._delegate_depth = 1
    db.create_session(owner.session_id, source="delegate", parent_session_id=HOME_SESSION_ID)
    child = _open(owner, "Confirm the available slot")
    with ProjectStore(owner) as store:
        worker = store.create("worker", "Check for a slot", "")
        actor = SimpleNamespace(_session_db=db, session_id=worker["session_id"], _project_input_goal_id=child)
        db.create_session(actor.session_id, source="delegate", parent_session_id=owner.session_id)
        dispatch = store.enqueue(worker, "Book the appointment", {"goal_project_id": child})
        assert store.settle(worker, store.claim(worker), {"status": "completed", "summary": UNAVAILABLE})
        assert store.message(dispatch)["state"] == "completed"
        obsolete = _bind_timer(owner, child)
        assert admit_cron(get_job(obsolete), execution_id="original")[0]
        ensure_mail_input(owner, store, worker)
        pending = db._read_one("SELECT message_id FROM delegated_project_messages WHERE subagent_id=? AND state='pending'",
                               (worker["subagent_id"],))[0]
        message = store.claim(worker) if claimed else None
        assert not claimed or message["message_id"] == pending
        close_wait(store, child, "closed")
        new_job = _bind_timer(owner, child)
        if message:
            with pytest.raises(MailboxDeferred):
                stage_mail_input(actor, message, [])
            store.release(message)
        assert store.claim(worker) is None
        assert store.message(pending)["state"] == "cancelled"
        assert admit_cron(get_job(new_job), execution_id="replacement")[0]
        ensure_mail_input(owner, store, worker)
        valid = store.claim(worker)
        if claimed:
            set_goal_paused(store, child, True)
            with pytest.raises(MailboxDeferred):
                stage_mail_input(actor, valid, [])
            store.release(valid)
            assert store.claim(worker) is None
            assert store.message(valid["message_id"])["state"] == "pending"
            set_goal_paused(store, child, False)
            resumed = store.claim(worker)
            assert resumed["message_id"] == valid["message_id"]
            valid = resumed
        assert "Check the saved appointment" in stage_mail_input(actor, valid, [])[0]


def test_synchronous_orchestrator_uses_child_event_route_and_ignores_retired_result(main_home, monkeypatch):
    from tools.delegate_child_goals import publish_child_result
    from tools.delegate_mail_store import MailStore
    from tools.delegate_mail_work import ensure_mail_input, stage_mail_input
    from tools.delegate_project_goal import close_goal
    from tools.delegate_projects import _publish_completed

    _, db = main_home
    main = _actor(db)
    root = _open(main, APPOINTMENT)
    route = {"session_key": "agent:main:agentready:home", "origin_session_id": HOME_SESSION_ID,
             "platform": "agentready", "chat_id": HOME_SESSION_ID}
    monkeypatch.setattr("hermes_runtime.adapters.state.main_gateway_origin", lambda: route)
    with ProjectStore(main) as store:
        coordinator = store.create("coordinator", "Coordinate", "")
        owner = _child_actor(db, coordinator, root)
        db.create_session(owner.session_id, source="delegate", parent_session_id=HOME_SESSION_ID)
        store.enqueue(coordinator, "Coordinate", {"goal_project_id": root, "wake": False, "mail_results": True})
        assert store.settle(coordinator, store.claim(coordinator), {"status": "completed", "summary": "Started"})

        blocked = _open(owner, "Obtain the approval")
        state = _goal(owner, "block", project_id=blocked, blocker="Awaiting approval", unblock="Record approval")
        stale = publish_child_result(blocked, state)["message_id"]
        _goal(owner, "cancel", project_id=blocked)
        ready = _open(owner, "Confirm the appointment", slot=2)
        with ProjectStore(owner) as children:
            finished = close_goal(children, ready, "done")
        active = publish_child_result(ready, finished)["message_id"]

        ensure_mail_input(main, store, coordinator)
        message = store.claim(coordinator)
        origin = json.loads(message["origin_json"])
        assert origin["wake"] and origin["session_key"] == route["session_key"]
        assert json.loads(message["options_json"])["agent_mail_id"] == active
        text, metadata = stage_mail_input(owner, message, [])
        db.append_message(owner.session_id, "user", text, platform_message_id=message["message_id"],
                          display_kind="agent_message", display_metadata=metadata)
        with MailStore(owner) as mail:
            mail.acknowledge_recorded()
        summary = "The confirmed appointment is ready"
        result = {"status": "completed", "summary": summary}
        assert store.settle(coordinator, message, result)
        assert not result.get("goal_continuing")
        _publish_completed(store, coordinator, store.message(message["message_id"]), result)
    assert db._read_one("SELECT delivered_at FROM delegation_mail WHERE message_id=?", (stale,))[0] is None
    assert _pending_event(db, message["message_id"])["summary"] == summary


@pytest.mark.asyncio
async def test_orchestrator_and_two_workers_exchange_scoped_mail_and_parallel_work_without_waking_main(
    main_home, monkeypatch,
):
    from queue import Queue
    from threading import Barrier, Event

    from gateway.session_contract import SessionRef
    from gateway.session_controls import AuthorityConnection
    from hermes_runtime.adapters.state import main_gateway_origin
    from hermes_state_runtime import list_session_admissions
    from tools.approval_context import reset_current_session_key, set_current_session_key
    from tools.process_registry import process_registry

    home, db = main_home
    _offline_delegation_config(home)
    monkeypatch.setattr("agent.prompt_builder._probe_remote_backend", lambda *_: "Linux Docker fixture")
    monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")
    monkeypatch.setattr(process_registry, "completion_queue", Queue())
    runner, authority = await gateway_owner(home, db, monkeypatch, "two-workers")
    monkeypatch.setattr(authority, "_schedule", lambda ref: asyncio.create_task(authority._drain(ref)))
    connection = AuthorityConnection(authority, SimpleNamespace(write=lambda _frame: True), {
        "user_id": "fixture-panel", "provider": "local", "profile_id": str(home),
        "instance_id": "two-workers", "native_bootstrap": True,
    })
    assert "error" not in await connection.dispatch({"id": 1, "method": "session.resume",
        "params": {"session_id": HOME_SESSION_ID, "display_projection": True}})

    ids, outputs, main_calls = {}, [], []
    orch_exited_turn1 = Event()
    both_parallel = Barrier(2, timeout=15)
    worker_a_running = Event()
    orch_sent_live_followup = Event()
    orch_turn = [0]
    worker_b_rounds = [0]

    def verify(goals):
        verdicts = {}
        for pid, candidate in goals.items():
            values = _report_values(candidate["evidence"])
            if pid == ids.get("stage_a"):
                refs = tuple(ref for ref, text in values.items() if "FINAL_A_WITH_DETAIL" in text)
            elif pid == ids.get("stage_b"):
                refs = tuple(ref for ref, text in values.items() if "FINAL_B_DONE" in text)
            elif pid == ids.get("main"):
                refs = tuple(ref for ref, text in values.items() if "ALL_DONE_A_AND_B" in text)
            else:
                refs = ()
            verdicts[pid] = _GoalJudgment(evidence=refs) if refs else _GoalJudgment(
                missing_evidence="Final worker confirmation", next_step=None,
            )
        return verdicts

    def _main_turn(text, last_tool):
        main_calls.append(len(main_calls) + 1)
        if len(main_calls) == 1:
            return _as_goal("open", goal="Coordinate two workers", verification="Both workers confirmed")
        if len(main_calls) == 2:
            ids["main"] = last_tool["project_id"]
            return _spawn("orchestrator", "Coordinate worker A and worker B", background=True)
        if len(main_calls) == 3:
            ids["coordinator"] = last_tool["projects"][0]["subagent_id"]
            return _response("Принято.")
        assert "ALL_DONE_A_AND_B" in text
        if len(main_calls) == 4:
            return _as_goal("checkpoint", project_id=ids["main"], deliverable="ALL_DONE_A_AND_B")
        return _response("ALL_DONE_A_AND_B")

    def _orchestrator_turn(agent, text, last_tool):
        if "stage_a" not in ids:
            if last_tool.get("project_id"):
                ids["stage_a"] = last_tool["project_id"]
                return _spawn("worker-a", "Prepare initial draft A")
            return _as_goal("open", goal="Stage A", verification="A done", slot=1)
        if "worker_a" not in ids:
            ids["worker_a"] = last_tool["projects"][0]["subagent_id"]
            return _as_goal("open", goal="Stage B", verification="B done", slot=2)
        if "stage_b" not in ids:
            ids["stage_b"] = last_tool["project_id"]
            return _spawn("worker-b", "Prepare stage B and ask coordinator if needed")
        if "worker_b" not in ids:
            ids["worker_b"] = last_tool["projects"][0]["subagent_id"]
            assert "NEED_HINT_B" in text
            return _response(args={"action": "message", "subagent_id": ids["worker_b"],
                                  "message": "USE_POLICY_B", "event_id": "hint-b"})
        if orch_turn[0] == 0:
            orch_turn[0] = 1
            orch_exited_turn1.set()
            return _response("Orchestrator waiting for B after early yield.")
        if orch_turn[0] == 1:
            return _orchestrator_followup_turn(agent)
        with ProjectStore(agent) as store:
            from tools.delegate_project_goal import read_goal

            done = all(read_goal(store, ids[s])["status"] == "done" for s in ("stage_a", "stage_b"))
        return _response("ALL_DONE_A_AND_B" if done else "Waiting for remaining stage.")

    def _orchestrator_followup_turn(agent):
        # Resumed from B's detached result mail: segment.selected_id is None, so
        # dispatch_goal_id returns parent_goal_id (no explicit project_goal select).
        assert agent._project_goal_segment.selected_id is None
        if "sent_a" not in ids:
            ids["sent_a"] = True
            return _response(args={"action": "message", "subagent_id": ids["worker_a"],
                                  "message": "FINALIZE_A", "event_id": "go-a"})
        if "sent_b" not in ids:
            ids["sent_b"] = True
            return _response(args={"action": "message", "subagent_id": ids["worker_b"],
                                  "message": "FINALIZE_B", "event_id": "go-b"})
        if "sent_live_a" not in ids:
            assert worker_a_running.wait(timeout=15), "Idle worker A did not wake while orchestrator is busy"
            ids["sent_live_a"] = True
            return _response(args={"action": "message", "subagent_id": ids["worker_a"],
                                  "message": "EXTRA_DETAIL_A", "event_id": "live-a"})
        orch_sent_live_followup.set()
        orch_turn[0] = 2
        return _response("Orchestrator dispatched parallel followups.")

    def _worker_turn(agent, text):
        key = db._read_one("SELECT project_key FROM delegated_projects WHERE subagent_id=?",
                           (agent._persistent_project_id,))[0]
        if key == "worker-a":
            if "FINALIZE_A" not in text:
                return _response("DRAFT_A_INITIAL")
            worker_a_running.set()
            if "EXTRA_DETAIL_A" not in text:
                both_parallel.wait()
                assert orch_sent_live_followup.wait(timeout=15)
                return _response(args={"action": "wait", "timeout_seconds": 5})
            return _response("FINAL_A_WITH_DETAIL")
        worker_b_rounds[0] += 1
        if "FINALIZE_B" in text:
            both_parallel.wait()
            return _response("FINAL_B_DONE")
        if worker_b_rounds[0] == 1:
            return _response(args={"action": "message", "subagent_id": "parent",
                                  "message": "NEED_HINT_B", "event_id": "ask-b"})
        if "USE_POLICY_B" not in text:
            return _response(args={"action": "wait", "timeout_seconds": 5})
        assert orch_exited_turn1.wait(timeout=15)
        return _response("B_STEP_1_AFTER_POLICY")

    def model(agent, payload, *_args, **_kwargs):
        messages = payload["messages"]
        text = json.dumps(messages)
        last_tool = next((json.loads(m["content"]) for m in reversed(messages) if m["role"] == "tool"), {})
        if agent.session_id == HOME_SESSION_ID:
            return _main_turn(text, last_tool)
        if agent._delegate_role == "orchestrator":
            return _orchestrator_turn(agent, text, last_tool)
        return _worker_turn(agent, text)

    async def execute(event, *_args):
        token = set_current_session_key(main_gateway_origin()["session_key"])
        agent = _agent(db)
        try:
            result = await asyncio.to_thread(agent.run_conversation, event.text)
            outputs.append(result["final_response"])
            return result["final_response"]
        finally:
            agent.close()
            reset_current_session_key(token)

    _models(monkeypatch, model, verify)
    monkeypatch.setattr(runner, "_handle_message_with_agent", execute)
    runner._running = True
    watcher = asyncio.create_task(runner._async_delegation_watcher(interval=0.02))
    try:
        assert "error" not in await connection.dispatch({"id": 2, "method": "prompt.submit", "params": {
            "session_id": HOME_SESSION_ID, "submission_id": "two-workers-goal",
            "text": "Coordinate worker A and worker B"}})
        await async_wait_until(
            lambda: "main" in ids and _snapshot(_actor(db), ids["main"])["status"] == "done"
            and any(row["content"] == "ALL_DONE_A_AND_B" and row.get("display_kind") != "hidden"
                    for row in db.get_messages(HOME_SESSION_ID)),
            timeout=25, what="two parallel workers finish via orchestrator",
        )
        await authority._drain(SessionRef(str(home), HOME_SESSION_ID))
    finally:
        runner._running = False
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
        from tests.hermes_runtime.test_project_goal_mail import _await_runner_tasks

        await _await_runner_tasks(runner, db)

    assert [out for out in outputs if out] == ["Принято."]
    assert main_calls == [1, 2, 3, 4, 5]
    admissions = list_session_admissions(db, session_id=HOME_SESSION_ID, pending_only=False)
    # Initial prompt, one orchestrator wake and one typed publication.
    assert len(admissions) == 3
    assert db._read_one("SELECT COUNT(*) FROM delegation_mail WHERE delivered_at IS NULL")[0] == 0
    assert db._read_one("SELECT COUNT(*) FROM delegated_project_messages WHERE subagent_id=?",
                        (ids["worker_a"],))[0] == 2
    assert db._read_one("SELECT COUNT(*) FROM delegated_project_messages WHERE subagent_id=?",
                        (ids["worker_b"],))[0] == 2


def test_parent_goal_message_isolation_and_project_owner_failure_does_not_orphan_pending(main_home, monkeypatch):
    from hermes_runtime.adapters.project_mail import _prepare
    from tools.delegate_mail import mail_action
    from tools.delegate_mail_store import MailStore
    from tools.delegate_mail_work import ensure_mail_input

    _, db = main_home
    main = _actor(db)
    parent_a = _open(main, "Parent A", slot=1)
    parent_b = _open(main, "Parent B", slot=2)
    with ProjectStore(main) as store:
        coordinator = store.create("coordinator", "Coordinate", "")
    db.create_session(coordinator["session_id"], source="delegate", parent_session_id=HOME_SESSION_ID,
                      model_config={"_delegate_from": HOME_SESSION_ID})
    orch_a = _child_actor(db, coordinator, parent_a)
    orch_b = _child_actor(db, coordinator, parent_b)
    stage_a1 = _open(orch_a, "Stage A1", slot=1)
    stage_a2 = _open(orch_a, "Stage A2", slot=2)
    stage_b1 = _open(orch_b, "Stage B1", slot=1)
    with ProjectStore(orch_a) as store:
        worker_1 = store.create("worker-1", "Run A1", "")
        worker_2 = store.create("worker-2", "Run A2", "")
        for worker in (worker_1, worker_2):
            db.create_session(worker["session_id"], source="delegate", parent_session_id=coordinator["session_id"],
                              model_config={"_delegate_from": coordinator["session_id"]})
        store.enqueue(worker_1, "Start A1", {"goal_project_id": stage_a1})
        assert store.settle(worker_1, store.claim(worker_1), {"status": "completed", "summary": "A1 init"})
        store.enqueue(worker_2, "Start A2", {"goal_project_id": stage_a2})
        assert store.settle(worker_2, store.claim(worker_2), {"status": "completed", "summary": "A2 init"})

    # Unselected orchestrator sends with parent_goal_id; sibling child & other parent stay isolated.
    orch_a._project_goal_segment.selected_id = None
    orch_b._project_goal_segment.selected_id = None
    from_parent_a = mail_action(orch_a, "message", worker_1["subagent_id"], "For A1 via parent A", "pa-1")["message_id"]
    from_parent_b = mail_action(orch_b, "message", worker_1["subagent_id"], "Foreign parent B", "pb-1")["message_id"]
    _goal(orch_a, "select", project_id=stage_a2)
    # Sending scoped to stage_a2 to worker_1 (executor of stage_a1) is rejected.
    with pytest.raises(ValueError, match="executor or orchestrator"):
        mail_action(orch_a, "message", worker_1["subagent_id"], "Cross-stage leak", "x-stage")

    active_worker_1 = SimpleNamespace(session_id=worker_1["session_id"], _session_db=db, _project_input_goal_id=stage_a1)
    with MailStore(active_worker_1) as inbox:
        assert [row["message_id"] for row in inbox.pending()] == [from_parent_a]
    # Foreign parent B message is filtered out for stage_a1, and cannot wake stage_a1 via child_scope_for_mail.
    assert from_parent_b != from_parent_a

    # Resolving _project_owner failure must not leave an orphaned pending row blocking retries.
    runner = SimpleNamespace(_session_db=db, _build_process_event_source=lambda _evt: None)
    event = {"delegation_id": from_parent_a, "session_key": "agent:main:agentready:home"}
    handled, resolved_parent, _ = _prepare(runner, event, HOME_SESSION_ID)
    assert handled is False and resolved_parent is None
    assert db._read_one("SELECT COUNT(*) FROM delegated_project_messages WHERE subagent_id=? AND state='pending'",
                        (worker_1["subagent_id"],))[0] == 0

    # Once owner resolves, retry succeeds and resolves worker_1's unique open child goal stage_a1.
    owner_stub = SimpleNamespace(session_id=coordinator["session_id"], _session_db=db, _delegate_depth=1,
                                 _project_mail_origin={"session_key": "agent:main:agentready:home",
                                                       "project_mail_root": HOME_SESSION_ID})
    monkeypatch.setattr("hermes_runtime.adapters.project_mail._project_owner", lambda *_a: owner_stub)
    handled, resolved_parent, project_id = _prepare(runner, event, HOME_SESSION_ID)
    assert handled is True and resolved_parent is owner_stub and project_id == worker_1["subagent_id"]
    queued = db._read_one("SELECT origin_json FROM delegated_project_messages WHERE subagent_id=? AND state='pending'",
                          (worker_1["subagent_id"],))
    origin = json.loads(queued[0])
    assert origin["goal_project_id"] == stage_a1
    assert origin["project_mail_root"] == HOME_SESSION_ID

    # If a worker has two open child goals under the same parent, child_scope_for_mail stays on parent_goal_id,
    # and active worker_2 on stage_a2 does NOT receive the ambiguous parent_a message in MailStore.pending().
    with ProjectStore(orch_a) as store:
        other_stage = _open(orch_a, "Stage A3", slot=3)
        store.enqueue(worker_2, "Also own A3", {"goal_project_id": other_stage})
        assert store.settle(worker_2, store.claim(worker_2), {"status": "completed", "summary": "A3 init"})
        orch_a._project_goal_segment.selected_id = None
        ambiguous = mail_action(orch_a, "message", worker_2["subagent_id"], "Ambiguous", "ambig")["message_id"]
        active_worker_2 = SimpleNamespace(session_id=worker_2["session_id"], _session_db=db, _project_input_goal_id=stage_a2)
        with MailStore(active_worker_2) as inbox:
            assert inbox.pending() == []
        # Pausing one of the two stages must NOT make the other look uniquely owned.
        store.pause(other_stage, True)
        with MailStore(active_worker_2) as inbox:
            assert inbox.pending() == []
        store.pause(other_stage, False)
        ensure_mail_input(orch_a, store, worker_2, mail_id=ambiguous)
        claim = store.claim(worker_2)
        assert json.loads(claim["origin_json"])["goal_project_id"] == parent_a

    # Pausing worker_1's sole child stage blocks parent_a mail from waking worker_1 under parent_a.
    with ProjectStore(orch_a) as store:
        assert store.settle(worker_1, store.claim(worker_1), {"status": "completed", "summary": "Done A1"})
        store.pause(stage_a1, True)
        orch_a._project_goal_segment.selected_id = None
        paused_mail = mail_action(orch_a, "message", worker_1["subagent_id"], "While paused", "paused-a1")["message_id"]
        assert ensure_mail_input(orch_a, store, worker_1, mail_id=paused_mail) is None
        paused_handled, paused_parent, _ = _prepare(
            runner, {"delegation_id": paused_mail, "session_key": "agent:main:agentready:home"}, HOME_SESSION_ID,
        )
        assert paused_handled is False and paused_parent is None
        store.pause(stage_a1, False)
    # Also ensure stage_b1 stays untouched.
    assert _snapshot(orch_b, stage_b1)["status"] == "ready"


def _make_telegram_adapter():
    from gateway.config import Platform, PlatformConfig
    from gateway.platforms.base import BasePlatformAdapter, SendResult

    class _Adapter(BasePlatformAdapter):
        def __init__(self):
            super().__init__(PlatformConfig(enabled=True, token="owned-fixture"), Platform.TELEGRAM)
            self.deliveries = []

        async def connect(self, *, is_reconnect=False):
            return True

        async def disconnect(self):
            pass

        async def send(self, chat_id, content, reply_to=None, metadata=None):
            self.deliveries.append({"chat_id": chat_id, "content": content})
            return SendResult(success=True, message_id=f"tg-{len(self.deliveries)}")

        async def edit_message(self, chat_id, message_id, content, *, finalize=False):
            return SendResult(success=True, message_id=message_id)

        async def send_typing(self, chat_id, metadata=None):
            pass

        async def get_chat_info(self, chat_id):
            return {"id": chat_id}

    return _Adapter()


async def _bind_telegram_bot_mode(home, db, monkeypatch, instance_id):
    from datetime import datetime
    from queue import Queue

    from gateway.config import Platform
    from gateway.session import SessionEntry
    from hermes_runtime.sessions import HOME_SESSION_KEY
    from tests.hermes_runtime.test_project_goal_mail import gateway_owner
    from tools.process_registry import process_registry

    _offline_delegation_config(home)
    monkeypatch.setattr("agent.prompt_builder._probe_remote_backend", lambda *_: "Linux Docker fixture")
    monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "tg-user-1")
    monkeypatch.setattr(process_registry, "completion_queue", Queue())
    runner, authority = await gateway_owner(home, db, monkeypatch, instance_id)
    monkeypatch.setattr(authority, "_schedule", lambda ref: asyncio.create_task(authority._drain(ref)))
    adapter = _make_telegram_adapter()
    adapter.gateway_runner = runner
    runner.adapters[Platform.TELEGRAM] = adapter
    runner._wire_adapter_handlers(adapter)
    source = adapter.build_source(chat_id="tg-chat-1", chat_type="dm", user_id="tg-user-1")
    now = datetime.now()
    entry = SessionEntry(HOME_SESSION_KEY, HOME_SESSION_ID, now, now, origin=source, platform=source.platform)
    db._conn.execute(
        "INSERT OR REPLACE INTO gateway_routing(scope,session_key,entry_json,updated_at) VALUES(?,?,?,?)",
        (str(runner.config.sessions_dir.resolve()), HOME_SESSION_KEY, json.dumps(entry.to_dict()), now.timestamp()),
    )
    db._conn.commit()
    return runner, authority, adapter, source


@pytest.mark.asyncio
async def test_telegram_bot_mode_receives_only_final_result_not_internal_subagent_mail(main_home, monkeypatch):
    from gateway.platforms.event import MessageEvent
    from tools.approval_context import reset_current_session_key, set_current_session_key
    from gateway.session_contract import SessionRef
    from hermes_runtime.adapters.goal_turn import _GoalJudgment
    from hermes_runtime.adapters.state import main_gateway_origin
    from hermes_state_runtime import list_session_admissions
    from tests.waiting import async_wait_until

    home, db = main_home
    runner, authority, adapter, source = await _bind_telegram_bot_mode(home, db, monkeypatch, "tg-final-only")
    assert main_gateway_origin()["platform"] == "telegram"
    ids, main_calls, orch_turn = {}, [], [0]

    def verify(goals):
        verdicts = {}
        for pid, data in goals.items():
            target = "TELEGRAM_FINAL_VERIFIED" if pid == ids.get("main") else "INTERNAL_WORKER_DONE"
            refs = tuple(ref for ref, text in _report_values(data["evidence"]).items() if target in text)
            verdicts[pid] = _GoalJudgment(evidence=refs) if refs else _GoalJudgment(
                missing_evidence="Await worker", next_step=None,
            )
        return verdicts

    def model(agent, payload, *_args, **_kwargs):
        messages = payload["messages"]
        text = json.dumps(messages)
        last_tool = next((json.loads(m["content"]) for m in reversed(messages) if m["role"] == "tool"), {})
        if agent.session_id == HOME_SESSION_ID:
            main_calls.append(len(main_calls) + 1)
            if len(main_calls) == 1:
                return _as_goal("open", goal="Deliver final report to Telegram", verification="Verified report")
            if len(main_calls) == 2:
                ids["main"] = last_tool["project_id"]
                return _spawn("orchestrator", "Run stage and report back", background=True)
            if len(main_calls) == 3:
                return _response("Принято.")
            assert "TELEGRAM_FINAL_VERIFIED" in text
            if len(main_calls) == 4:
                return _as_goal("checkpoint", project_id=ids["main"], deliverable="TELEGRAM_FINAL_VERIFIED")
            return _response("MAIN_MODEL_FINAL")
        if agent._delegate_role == "orchestrator":
            if "stage" not in ids:
                if last_tool.get("project_id"):
                    ids["stage"] = last_tool["project_id"]
                    return _as_goal("checkpoint", project_id=ids["stage"], deliverable="INTERNAL_CHILD_DELIVERABLE")
                return _as_goal("open", goal="Internal stage", verification="Worker done", slot=1)
            if "worker" not in ids:
                if "projects" not in last_tool:
                    assert last_tool["success"]
                    return _spawn("worker", "Start internal stage")
                ids["worker"] = last_tool["projects"][0]["subagent_id"]
                return _response(args={"action": "message", "subagent_id": ids["worker"],
                                      "message": "INTERNAL_SECRET_STEP", "event_id": "tg-step-2"})
            if orch_turn[0] == 0:
                orch_turn[0] = 1
                return _response("INTERNAL_ORCH_INTERMEDIATE")
            return _response("TELEGRAM_FINAL_VERIFIED")
        return _response("INTERNAL_WORKER_DONE" if "INTERNAL_SECRET_STEP" in text else "INTERNAL_DRAFT")

    async def execute(event, *_args):
        token = set_current_session_key(main_gateway_origin()["session_key"])
        agent = _agent(db)
        try:
            result = await asyncio.to_thread(agent.run_conversation, event.text)
            return result["final_response"]
        finally:
            agent.close()
            reset_current_session_key(token)

    _models(monkeypatch, model, verify)
    monkeypatch.setattr(runner, "_handle_message_with_agent", execute)
    runner._running = True
    watcher = asyncio.create_task(runner._async_delegation_watcher(interval=0.02))
    try:
        await adapter.handle_message(MessageEvent(text="Run delegated task", source=source, message_id="tg-in-1"))
        await async_wait_until(lambda: len(adapter.deliveries) >= 2, timeout=25, what="Telegram final delivery")
        await authority._drain(SessionRef(str(home), HOME_SESSION_ID))
    finally:
        runner._running = False
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
        from tests.hermes_runtime.test_project_goal_mail import _await_runner_tasks

        await _await_runner_tasks(runner, db)

    delivered = [item["content"] for item in adapter.deliveries]
    assert delivered == ["Принято.", "TELEGRAM_FINAL_VERIFIED"]
    assert not any("INTERNAL_" in text or "Agent message" in text for text in delivered)
    assert main_calls == [1, 2, 3, 4, 5]
    assert len(list_session_admissions(db, session_id=HOME_SESSION_ID, pending_only=False)) == 3


async def _prepare_telegram_goal_route(runner, authority, adapter, source, monkeypatch, *, expected_error):
    from gateway.platforms.event import MessageEvent
    from hermes_runtime.adapters.state import main_gateway_origin

    await adapter.handle_message(MessageEvent(text="Готов к работе?", source=source, message_id="tg-warmup"))
    await async_wait_until(lambda: adapter.deliveries, what="ordinary Telegram reply")
    [ordinary] = adapter.deliveries
    assert ordinary["chat_id"] == source.chat_id
    if expected_error:
        assert ordinary["content"].startswith("Да.\n\n") and expected_error in ordinary["content"]
    else:
        assert ordinary["content"] == "Да."
    monkeypatch.setattr(authority, "_schedule", lambda _ref: None)
    # The fixture seeds SQLite after the gateway has loaded its routing cache.
    route_key = main_gateway_origin()["session_key"]

    def bind(entry):
        entry.origin = source
        entry.platform = source.platform

    assert runner.session_store._update_entry(route_key, bind)
    return ordinary


async def _assert_panel_goal_delivery(chat, frames, prior_assistant, visible, *, completions, snapshots_before_live):
    await async_wait_until(lambda: sum(frame["params"]["type"] == "message.complete" for frame in frames) == completions,
                           what="Panel completion events")
    replies = [chat.event(frame)["params"]["payload"]["text"] for frame in frames
               if frame["params"]["type"] in {"message.complete", "message.interim"}]
    assert [text for text in replies if text] == visible
    assert not any(frame["params"]["type"] == "message.delta" for frame in frames)
    snapshot = await chat.snapshot(history_native=True)
    assert [m["text"] for m in snapshot["messages"] if m["role"] == "assistant"] == [*prior_assistant, *visible]
    by_row = {m["row_id"]: m["text"] for m in snapshot["messages"] if m["role"] == "assistant"}
    for frame in frames:
        if frame["params"]["type"] == "message.interim":
            payload = chat.event(frame)["params"]["payload"]
            assert by_row[payload["row_id"]] == payload["text"]
    for snapshot in snapshots_before_live:
        [live_frame] = [frame["params"]["payload"] for frame in frames
                        if frame["params"]["type"] == "message.interim"]
        [committed] = [row for row in snapshot["messages"]
                       if row["role"] == "assistant" and row["text"] == visible[0]]
        assert committed["row_id"] == live_frame["row_id"]


def _snapshot_before_publication(monkeypatch, chat, case, route):
    if (case, route) != ("single", "panel"):
        return []
    from gateway import session_goal_publication

    snapshots = []
    publish_one = session_goal_publication._publish_one

    async def resume_first(authority, ref, live, row):
        snapshots.append(await chat.snapshot(history_native=True))
        return await publish_one(authority, ref, live, row)

    monkeypatch.setattr(session_goal_publication, "_publish_one", resume_first)
    return snapshots



def _probe_publication_route(monkeypatch, runner, authority, source, adapter, case):
    from gateway import session_goal_publication

    if case not in {"adapter_missing", "route_rename", "route_owner", "route_revoked"}:
        return None
    from dataclasses import replace

    publish_one = session_goal_publication._publish_one
    route_key = authority.sessions[HOME_SESSION_ID].route
    original_origin = runner.session_store.lookup_by_session_key(route_key).origin
    checked = False
    connected = False

    def update_origin(**changes):
        def update(entry):
            entry.origin = replace(original_origin, **changes)
        assert runner.session_store._update_entry(route_key, update)

    async def change_route(authority, ref, live, row):
        nonlocal checked
        if case == "adapter_missing" and not connected:
            with monkeypatch.context() as outage:
                outage.setattr(runner, "_adapter_for_source", lambda _source: None)
                return await publish_one(authority, ref, live, row)
        if not checked:
            checked = True
            if case == "route_revoked":
                monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "unrelated-user")
            elif case == "route_rename":
                update_origin(user_name="New display name", chat_name="New title")
            elif case == "route_owner":
                update_origin(user_id="new-owner")
        return await publish_one(authority, ref, live, row)

    monkeypatch.setattr(session_goal_publication, "_publish_one", change_route)

    async def restore(ordinary, deliverable):
        nonlocal connected
        if case == "adapter_missing":
            assert adapter.deliveries == [ordinary]
            [publication] = session_goal_publication.pending_publications(authority, HOME_SESSION_ID)
            assert publication["status"] == "queued"
            # After a restart there may be no in-memory native binding or transport receipt.
            authority.sessions.pop(HOME_SESSION_ID)
            connected = True
            await session_goal_publication.publish_reconnected(runner, source.platform)
            assert adapter.deliveries == [ordinary, {"chat_id": source.chat_id, "content": deliverable}]
            assert session_goal_publication.pending_publications(authority, HOME_SESSION_ID) == []
        if case in {"route_rename", "route_owner"}:
            update_origin()
        if case == "route_revoked":
            monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", str(source.user_id))

    return restore


async def _consume_goal_publication_events(runner, authority, home, events):
    from gateway.run import _format_gateway_process_notification
    from gateway.session_contract import SessionRef
    from hermes_state_runtime import list_session_admissions

    db = authority.db
    if len(events) > 1:
        assert await asyncio.gather(*(
            runner._enqueue_process_completion_notification(_format_gateway_process_notification(event), event)
            for event in events
        )) == [True, True]
        await authority._drain(SessionRef(str(home), HOME_SESSION_ID))
        admissions = list_session_admissions(db, session_id=HOME_SESSION_ID, pending_only=False)
        for event in events:
            await runner._deliver_completion_notification(_format_gateway_process_notification(event), event)
        assert list_session_admissions(db, session_id=HOME_SESSION_ID, pending_only=False) == admissions
    else:
        await _consume(runner, authority, home, events[0])


@pytest.mark.asyncio
@pytest.mark.parametrize(("case", "route"), [
    (case, route)
    for case in ("single", "saved", "steering", "multiple", "footer", "stall", "repeat", "repetition", "retry")
    for route in ("panel", "telegram")
] + [
    (case, "telegram")
    for case in ("transport_retry", "adapter_missing", "route_rename", "route_owner", "route_revoked", "receipt_expiry")
])
async def test_background_deliverable_publishes_while_goal_stays_open(main_home, monkeypatch, route, case):
    """BF-11335: a chat delivery criterion can keep the Goal pending after the result is ready."""
    import sqlite3

    from gateway import session_goal_publication
    from gateway.session_contract import SessionRef
    from gateway.session_controls import AuthorityConnection
    from hermes_runtime.adapters.state import main_gateway_origin
    from hermes_runtime.adapters.turns import forward_to_active_turn
    from hermes_runtime.events import event_prompt
    from hermes_state_runtime import list_session_admissions
    from hermes_runtime.standalone.panel_chat import MainChat
    from tests.hermes_runtime.test_project_goal import _wake
    from tools.delegate_projects import _publish_completed

    home, db = main_home
    adapter = None
    if route == "telegram":
        runner, authority, adapter, source = await _bind_telegram_bot_mode(home, db, monkeypatch, "open-goal")
    else:
        _offline_delegation_config(home)
        monkeypatch.setattr("agent.prompt_builder._probe_remote_backend", lambda *_: "Linux Docker fixture")
        runner, authority = await gateway_owner(home, db, monkeypatch, "open-goal")
    runner.config.streaming.enabled = True
    assert main_gateway_origin()["platform"] == ("telegram" if route == "telegram" else "agentready")
    frames = []

    def write(frame):
        frames.append(frame)
        return True

    connection = AuthorityConnection(authority, SimpleNamespace(write=write), {
        "user_id": "fixture-panel", "provider": "local", "profile_id": str(home),
        "instance_id": authority.instance_id, "native_bootstrap": True,
    })

    class Client:
        async def rpc(self, method, **params):
            response = await connection.dispatch({"id": 1, "method": method, "params": params})
            assert "error" not in response, response
            return response["result"]

    chat = MainChat(Client())
    snapshots_before_live = _snapshot_before_publication(monkeypatch, chat, case, route)
    prior_assistant = []
    if route == "panel":
        before = await chat.snapshot(history_native=True)
        prior_assistant = [m["text"] for m in before["messages"] if m["role"] == "assistant"]
    owner = _actor(db)
    criterion = "Summary sent to Mike"
    project_id = _goal(owner, "open", goal="Summarize the worker's findings", verification=criterion)["project_id"]
    deliverable = "Итог: обработано 12 из 12 записей."
    expected = {project_id: deliverable}
    if case == "saved":
        _goal(owner, "checkpoint", project_id=project_id, deliverable=deliverable)
    if case in {"multiple", "repetition", "retry", "transport_retry", "receipt_expiry"}:
        second_id = _goal(owner, "open", goal="Summarize a second project", verification=criterion, slot=2)["project_id"]
        expected[second_id] = "Второй итог."
    human_reply = "Уточнение принято."
    checkpoints = [
        _as_goal("checkpoint", project_id=pid, deliverable=text) for pid, text in expected.items()
    ]
    if case == "saved":
        # notify on the deliverable must not author a second model reply.
        checkpoints.append(_as_goal("checkpoint", project_id=project_id, deliverable=deliverable, notify=True))
    if case == "steering":
        from tools import delegate_project_goal

        checkpoint = delegate_project_goal._checkpoint

        def checkpoint_then_steer(*args):
            saved = checkpoint(*args)
            assert forward_to_active_turn(event_prompt("Учти уточнение.", "agentready", "panel:goal-clarification", {}))
            return saved

        monkeypatch.setattr(delegate_project_goal, "_checkpoint", checkpoint_then_steer)

    if case in {"retry", "receipt_expiry"}:
        from gateway import delivery_ledger

        settle = session_goal_publication._settle
        failed = False

        def transient_settle(*args):
            nonlocal failed
            if not failed:
                failed = True
                if case == "receipt_expiry":
                    import time

                    identity = delivery_ledger.GOAL_PUBLICATION_PREFIX + args[1]["admission_id"]
                    assert delivery_ledger.obligation_state(identity) == "delivered"
                    with delivery_ledger._DB_LOCK, delivery_ledger._transaction() as conn:
                        delivery_ledger._prune_unlocked(conn, time.time() + 2 * delivery_ledger._RETENTION_SECONDS)
                raise sqlite3.OperationalError("fixture: database is locked")
            return settle(*args)

        monkeypatch.setattr(session_goal_publication, "_settle", transient_settle)
        monkeypatch.setattr("gateway.session_settlement_recovery._SETTLE_RETRY_DELAYS_S", (0,))

    final = human_reply if case == "steering" else "MODEL_FINAL: the summary is ready."
    if case == "repetition":
        final = "WORKER_ONLY: The same fragment. " * 130
    followup = [checkpoints[0]] if case == "repeat" else []
    responses = iter([
        *checkpoints,
        *([_response("WORKER_ONLY: private status. Let me now update it.")] if case == "stall" else []),
        _response(final),
        *followup,
        _response("Нового нет."),
    ])
    steps = 0
    footer_error = "Could not find old_string"

    def fail_patch(agent):
        agent._record_file_mutation_result("patch", {"path": str(home / "report.md")},
                                           json.dumps({"error": footer_error}), is_error=True)

    def model(agent, payload, *_args, **_kwargs):
        nonlocal steps
        latest = payload["messages"][-1].get("content", "")
        if "Готов к работе?" in latest:
            if case == "footer":
                fail_patch(agent)
            return _response("Да.")
        assert project_id in json.dumps(payload["messages"])
        if case == "steering" and steps == 1:
            assert "Учти уточнение." in latest
        else:
            assert agent.stream_delta_callback is None
        if case == "footer" and steps == 1:
            fail_patch(agent)
        steps += 1
        return next(responses)

    def verify(goals):
        assert set(goals) == set(expected)
        for pid, goal in goals.items():
            assert goal["contract"]["verification"] == criterion
            assert any(item["kind"] == "deliverable" and item["value"] == expected[pid]
                       for item in goal["evidence"].values())
        return {pid: _GoalJudgment(missing_evidence=criterion,
                                   next_step="Recheck the delivery receipt" if pid == project_id else None)
                for pid in goals}

    _models(monkeypatch, model, verify)
    if adapter is not None:
        ordinary = await _prepare_telegram_goal_route(runner, authority, adapter, source, monkeypatch,
                                                       expected_error=footer_error if case == "footer" else None)
    if case == "transport_retry":
        import sqlite3
        from gateway import delivery_ledger
        from gateway.platforms.base import SendResult

        send = adapter._send_with_retry
        write_state = delivery_ledger._write_state
        receipt_writes = []

        def fail_first_receipt(identity, state, error):
            if identity.startswith(delivery_ledger.GOAL_PUBLICATION_PREFIX) and state == "delivered":
                receipt_writes.append(identity)
                if len(receipt_writes) == 1:
                    raise sqlite3.OperationalError("database is locked")
            write_state(identity, state, error)

        monkeypatch.setattr(delivery_ledger, "_write_state", fail_first_receipt)

        async def disconnect_once(**_kwargs):
            monkeypatch.setattr(adapter, "_send_with_retry", send)
            return SendResult(success=False, error="send_path_degraded")

        monkeypatch.setattr(adapter, "_send_with_retry", disconnect_once)
        monkeypatch.setattr(runner, "_schedule_flood_redelivery", lambda *_args, **_kwargs: None)
    restore_route = _probe_publication_route(monkeypatch, runner, authority, source if adapter else None, adapter, case)
    events = []
    with ProjectStore(owner) as store:
        for pid in expected:
            worker = store.create(f"report-worker-{pid}", "Collect the findings", "")
            message_id = store.enqueue(worker, "Collect the findings", {
                **main_gateway_origin(), "goal_project_id": pid, "wake": True,
            }, "collect-findings")
            message = store.claim(worker)
            assert message["message_id"] == message_id
            receipt = {"status": "completed", "summary": "WORKER_ONLY: 12 records processed."}
            assert store.settle(worker, message, receipt)
            _publish_completed(store, worker, store.message(message_id), receipt)
            events.append(_wake(db, message_id))

    await _consume_goal_publication_events(runner, authority, home, events)
    if restore_route is not None:
        await restore_route(ordinary, deliverable)
    if case == "transport_retry":
        assert adapter.deliveries == [ordinary]
        unmounted = authority.sessions.pop(HOME_SESSION_ID)
        try:
            with monkeypatch.context() as revoked:
                revoked.setenv("TELEGRAM_ALLOWED_USERS", "unrelated-user")
                assert await runner._redeliver_failed_obligations_for_platform(source.platform) == 0
                assert adapter.deliveries == [ordinary]
            assert await runner._redeliver_failed_obligations_for_platform(source.platform) == 1
        finally:
            authority.sessions[HOME_SESSION_ID] = unmounted
        await authority._drain(SessionRef(str(home), HOME_SESSION_ID))
        assert len(receipt_writes) == 3 and receipt_writes[0] == receipt_writes[1] != receipt_writes[2]
    if case != "repetition":
        assert _snapshot(owner, project_id)["status"] == "ready"
        await _consume(runner, authority, home, _wake(db, "main-goal-"))

    visible = list(expected.values())
    if case in {"route_owner", "route_revoked"}:
        [publication] = [row for row in list_session_admissions(db, session_id=HOME_SESSION_ID, pending_only=False)
                         if row["principal_id"] == session_goal_publication.PRINCIPAL]
        assert (publication["status"], publication["outcome"]) == ("terminal", "rejected")
        visible = []
    if case == "steering":
        visible.append(human_reply)
    if adapter is not None:
        assert adapter.deliveries == [ordinary, *({"chat_id": source.chat_id, "content": text} for text in visible)]
    if route == "panel":
        await _assert_panel_goal_delivery(chat, frames, prior_assistant, visible,
                                          completions=1 if case == "repetition" else 2,
                                          snapshots_before_live=snapshots_before_live)
    saved = _snapshot(owner, project_id)
    if case == "repetition":
        assert saved["status"] != "done"
    else:
        assert saved["status"] == "pending" and saved.get("wake_id") is None
        recheck = db.get_messages(HOME_SESSION_ID)[-1]
        assert recheck["content"] == "Нового нет." and recheck["display_kind"] == "hidden"


@pytest.mark.asyncio
async def test_goal_publication_recovers_behind_unknown_without_running_other_inputs(main_home, monkeypatch):
    """The accepted checkpoint and its visible row survive even when its originating model claim does not."""
    import sqlite3

    from gateway.session_contract import Principal, SessionRef, Submission
    from gateway.session_goal_publication import PRINCIPAL, pending_publications
    from hermes_runtime.adapters.goal_turn import GoalSegment, admitted_input
    from hermes_state_runtime import RuntimeStoreError, admit_session_input, get_session_admission

    home, db = main_home
    _, authority = await gateway_owner(home, db, monkeypatch, "checkpoint-owner")
    ref = SessionRef(str(home), HOME_SESSION_ID)
    live = authority.sessions[ref.session_id]
    with pytest.raises(RuntimeStoreError, match="permission_denied"):
        admit_session_input(db, epoch=authority.epoch, principal_id=PRINCIPAL,
                            session_id=ref.session_id, request_id="forged", payload={"text": "Forged"})
    source = {
        "identity": "fixture-worker-receipt", "owner": ref.session_id, "route": live.route, "target": ref.session_id,
    }
    wake = admit_session_input(db, epoch=authority.epoch, principal_id="automation:" + live.route,
        session_id=ref.session_id, request_id=source["identity"],
        payload={"text": "Background wake", "local_automation_v1": source})
    claimed, _ = await authority._claim_next(ref, live)
    assert claimed["admission_id"] == wake["admission_id"]

    actor = _actor(db)
    project_id = _open(actor, "Return the report")
    actor._agentready_active_turn.goal_segment = GoalSegment(wake["admission_id"], True, quiet_source=True)
    checkpoint = {"action": "project_goal", "op": "checkpoint", "project_id": project_id, "deliverable": "Ready report."}
    from tools.delegate_project_goal import dispatch
    append = db._append_messages_in_transaction

    def fail_append(*_args, **_kwargs):
        raise sqlite3.OperationalError("fixture: database is locked")

    token = admitted_input.set({**claimed, "generation": claimed["generation"] + 1})
    try:
        assert json.loads(dispatch(actor, checkpoint))["error"] == "admission_conflict"
    finally:
        admitted_input.reset(token)
    token = admitted_input.set(claimed)
    try:
        monkeypatch.setattr(db, "_append_messages_in_transaction", fail_append)
        assert "error" in json.loads(dispatch(actor, checkpoint))
        assert pending_publications(authority, ref.session_id) == []
        assert _snapshot(actor, project_id)["evidence"] == {}
        assert all(row["content"] != checkpoint["deliverable"] for row in db.get_messages(ref.session_id))
        monkeypatch.setattr(db, "_append_messages_in_transaction", append)
        assert json.loads(dispatch(actor, checkpoint))["success"]
        [publication] = pending_publications(authority, ref.session_id)
        assert publication["principal_id"] == PRINCIPAL
    finally:
        admitted_input.reset(token)

    principal = Principal("fixture-panel", str(home), frozenset({"session:submit"}), "fixture")
    queued = await authority.submit(principal, Submission(ref=ref, request_id="ordinary", intent="queue",
                                                           payload={"text": "Must remain queued"}))
    _, recovered = await gateway_owner(home, db, monkeypatch, "restarted-checkpoint-owner")
    await recovered._drain(ref)
    assert get_session_admission(db, admission_id=wake["admission_id"])["status"] == "unknown"
    assert get_session_admission(db, admission_id=queued.admission_id)["status"] == "queued"
    committed = get_session_admission(db, admission_id=publication["admission_id"])
    assert (committed["status"], committed["outcome"]) == ("terminal", "completed")
    restored_events = recovered.sessions[ref.session_id].event_stream
    epoch, _ = restored_events.watermark()
    frames = restored_events.since(epoch, 0)["events"]
    assert [frame["payload"]["text"] for frame in frames if frame["type"] == "message.interim"] == [
        checkpoint["deliverable"]]
    assert [row["content"] for row in db.get_messages(ref.session_id)].count(checkpoint["deliverable"]) == 1
    assert all(row["content"] != "Must remain queued" for row in db.get_messages(ref.session_id))


@pytest.mark.asyncio
async def test_orchestrator_escalation_under_direct_routing_delivers_once(main_home, monkeypatch):
    from gateway.platforms.event import MessageEvent
    from tools.approval_context import reset_current_session_key, set_current_session_key
    from gateway.session_contract import SessionRef
    from hermes_runtime.adapters import goal_turn
    from hermes_runtime.adapters.goal_turn import _GoalJudgment
    from hermes_runtime.adapters.state import main_gateway_origin
    from hermes_state_runtime import list_session_admissions
    from tests.waiting import async_wait_until
    from tools.delegate_mail import publish_pending_mail
    from tools.delegate_project_recovery import publish_recovery_wakeups

    home, db = main_home
    runner, authority, adapter, source = await _bind_telegram_bot_mode(home, db, monkeypatch, "tg-escalation-once")
    ids, main_calls, orch_turn = {}, [], [0]

    def verify(goals):
        return {pid: _GoalJudgment(missing_evidence="Needs user credentials", next_step=None) for pid in goals}

    def model(agent, payload, *_args, **_kwargs):
        messages = payload["messages"]
        text = json.dumps(messages)
        last_tool = next((json.loads(m["content"]) for m in reversed(messages) if m["role"] == "tool"), {})
        if agent.session_id == HOME_SESSION_ID:
            main_calls.append(len(main_calls) + 1)
            if len(main_calls) == 1:
                return _as_goal("open", goal="Deploy with credentials", verification="Deployed")
            if len(main_calls) == 2:
                ids["main"] = last_tool["project_id"]
                return _spawn("orchestrator", "Coordinate deploy", background=True)
            if len(main_calls) == 3:
                return _response("Принято.")
            assert "MISSING_API_TOKEN" in text
            return _response("ESCALATION: MISSING_API_TOKEN")
        if agent._delegate_role == "orchestrator":
            if "stage" not in ids:
                if last_tool.get("project_id"):
                    ids["stage"] = last_tool["project_id"]
                    return _spawn("worker", "Check deployment prerequisites")
                return _as_goal("open", goal="Deploy stage", verification="Deployed", slot=1)
            if "worker" not in ids:
                ids["worker"] = last_tool["projects"][0]["subagent_id"]
                return _response(args={"action": "message", "subagent_id": ids["worker"],
                                      "message": "RUN_DEPLOY_CHECK", "event_id": "esc-check"})
            if orch_turn[0] == 0:
                orch_turn[0] = 1
                return _response("Orchestrator waiting for deploy check.")
            if "blocked_stage" not in ids:
                ids["blocked_stage"] = True
                return _as_goal("block", project_id=ids["stage"],
                                blocker="MISSING_API_TOKEN", unblock="Provide API token")
            return _response("Blocked on MISSING_API_TOKEN; user action needed.")
        return _response("BLOCKER: MISSING_API_TOKEN" if "RUN_DEPLOY_CHECK" in text else "PREREQ_INITIAL")

    async def execute(event, *_args):
        token = set_current_session_key(main_gateway_origin()["session_key"])
        agent = _agent(db)
        try:
            result = await asyncio.to_thread(agent.run_conversation, event.text)
            return result["final_response"]
        finally:
            agent.close()
            reset_current_session_key(token)

    _models(monkeypatch, model, verify)
    monkeypatch.setattr(runner, "_handle_message_with_agent", execute)
    runner._running = True
    watcher = asyncio.create_task(runner._async_delegation_watcher(interval=0.02))
    try:
        await adapter.handle_message(MessageEvent(text="Deploy service", source=source, message_id="tg-esc-1"))
        await async_wait_until(lambda: len(adapter.deliveries) >= 2, timeout=25, what="escalation reaches Telegram")
        await authority._drain(SessionRef(str(home), HOME_SESSION_ID))
    finally:
        runner._running = False
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
        from tests.hermes_runtime.test_project_goal_mail import _await_runner_tasks

        await _await_runner_tasks(runner, db)

    assert [item["content"] for item in adapter.deliveries] == ["Принято.", "ESCALATION: MISSING_API_TOKEN"]
    assert main_calls == [1, 2, 3, 4]
    assert len(list_session_admissions(db, session_id=HOME_SESSION_ID, pending_only=False)) == 2
    # Subsequent recovery sweeps MUST NOT duplicate the escalation.
    goal_turn.recover()
    assert publish_pending_mail() == 0
    assert publish_recovery_wakeups() == 0
    assert len(list_session_admissions(db, session_id=HOME_SESSION_ID, pending_only=False)) == 2
