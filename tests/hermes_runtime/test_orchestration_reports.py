"""Assignment trees through native project claims, report acceptance and delivery."""

import json

import pytest

from hermes_runtime.adapters.assignments_turn import review_open_assignments
from hermes_runtime.sessions import HOME_SESSION_ID
from run_agent import AIAgent
from tests.hermes_runtime.test_assignment_dependencies import (
    accept, call, deliver, plan, queue, wakes,
)
from tests.hermes_runtime.test_assignments import _claim_child, _settle_report
from tests.tools.test_delegate_mail_live import _response
from tools.assignments import AssignmentStore, active_input, assignment, finish_state
from tools.delegate_project_store import ProjectStore, _transaction
from tools.delegate_projects import _build_child

pytest_plugins = ["tests.hermes_runtime.test_assignment_dependencies"]

CRITERIA = ["Сформулировать три различимых варианта названия/позиционирования",
            "Выбрать один вариант", "Зафиксировать принятое решение v1 с кратким обоснованием"]
MAIL = "agent-mail-" + "5" * 32


def test_unmatched_steps_are_real_obligations_and_mail_is_not_a_report(actor):
    parent = plan(actor, "P", required_steps=["A: выбрать название", "Собрать итог"])
    aid = plan(actor, "A", parent_assignment_id=parent, step_key="A", required_steps=CRITERIA)
    _, project, message = _claim_child(actor, aid, "obed-v-put-a")
    with ProjectStore(actor) as projects, AssignmentStore(actor) as store:
        child, prompt = _build_child(actor, projects, project, message)
        try:
            context = json.loads(prompt.split("[Assignment] ")[1])
            assert set(context["required_steps"]) == set(context["missing_steps"]) == set(CRITERIA)
            assert context["children"] == [] and context["revision"] == ""
            assert "delegate_task" in child.valid_tool_names
            with _transaction() as conn:
                assert active_input(conn, child) == aid
                data = assignment(conn, aid)
                assert data["executor_id"] == project["subagent_id"] and data["generation"] == 1
                assert finish_state(conn, data, child._delegation_id) == "work"
            nudge = review_open_assignments(child, '{"decision_v1":"Обед в офис"}')
            assert all(key in nudge for key in CRITERIA)
            assert "Unexpected fields" in call(child, action="assignment", op="update",
                                               assignment_id=aid, step_key="A")["error"]
            assert "another conversation" in call(child, action="assignment", op="close",
                                                  assignment_id=aid, result="v1")["error"]
        finally:
            child.close()
        _settle_report(actor, project, message, '{"decision_v1":"Обед в офис"}')
        result = json.loads(projects.message(message["message_id"])["result_json"])
        assert result["status"] == "waiting" and result["summary"] is None
        for _ in range(3):
            retry = projects.claim(project)
            _settle_report(actor, project, retry, '{"decision_v1":"Обед в офис"}')
        assert store.get(aid)["status"] == "blocked"
        assert store.get(aid)["report_id"] is None
        assert "report_id" in call(actor, action="read", subagent_id=project["subagent_id"])["note"]
        close = dict(action="assignment", op="close", assignment_id=aid, reason="verified")
        assert "error" in call(actor, **close)
        errors = [call(actor, **close, accept_report_id=mid)["error"] for mid in (MAIL, message["message_id"])]
        assert store.get(aid)["accepted_id"] is None
        assert all("report_id=null" in error and all(key in error for key in CRITERIA) for error in errors)
        assert "Cannot remove mandatory steps" in call(
            actor, action="assignment", op="update", assignment_id=aid, required_steps=[]
        )["error"]
        assert "step_key" in nudge and "revision" in nudge
        assert context["step_key"] == "A"


def test_leaf_criteria_and_parent_keys_are_distinct(actor):
    parent = plan(actor, "P", required_steps=["A"], revision="v1")
    aid = plan(actor, "A", parent_assignment_id=parent, step_key="A", revision="v1", criteria="\n".join(CRITERIA))
    _, project, message = _claim_child(actor, aid, "leaf")
    with ProjectStore(actor) as projects, AssignmentStore(actor) as store:
        child, prompt = _build_child(actor, projects, project, message)
        try:
            context = json.loads(prompt.split("[Assignment] ")[1])
            assert context["criteria"].splitlines() == CRITERIA
            assert context["required_steps"] == context["missing_steps"] == []
            assert store.get(parent)["missing_steps"] == ["A"]
            with _transaction() as conn:
                assert finish_state(conn, assignment(conn, aid), child._delegation_id) == "report"
            assert review_open_assignments(child, "v1") is None
        finally:
            child.close()
        mid = _settle_report(actor, project, message, "v1")
        error = call(actor, action="assignment", op="close", assignment_id=aid,
                     accept_report_id=MAIL, reason="verified")["error"]
        assert store.get(aid)["accepted_id"] is None
        assert mid in error and "report_id" in error
        assert context["step_key"] == "A"
        accept(actor, aid, mid, "close")
        assert store.get(parent)["missing_steps"] == []


@pytest.mark.parametrize("change", [{"revision": "v2"}, {"required_steps": ["review"]}])
def test_report_replay_after_plan_change_explains_why_acceptance_is_blocked(actor, change):
    aid = plan(actor, "A", revision="v1")
    _, project, message = _claim_child(actor, aid, "concept")
    mid = _settle_report(actor, project, message, "v1")
    assert mid.startswith("project-msg-")
    assert call(actor, action="assignment", op="update", assignment_id=aid, **change)["success"]
    error = call(actor, action="assignment", op="close", assignment_id=aid,
                 accept_report_id=mid, reason="verified")["error"]
    with AssignmentStore(actor) as store:
        current = store.get(aid)
        assert current["accepted_id"] is None and current["status"] == "active"
        assert f"report_id={mid}" in error
        assert f"missing_steps={current['missing_steps']}" in error
        assert f"revision={current['revision']!r}" in error


@pytest.mark.asyncio
async def test_two_dependents_receive_one_accepted_revision_and_main_delivers_once(actor, main_home, monkeypatch):
    from types import SimpleNamespace
    from gateway.run import GatewayRunner
    from gateway.session_authority import initialize_session_authority
    from gateway.session_controls import AuthorityConnection
    from gateway.session_context import set_session_vars
    from hermes_runtime.adapters.main_history import history_page
    from tests.hermes_runtime.test_panel_main_bootstrap import resume
    from tests.waiting import async_wait_until
    from tools.async_delegation import has_live_for_session

    home, db = main_home
    monkeypatch.setenv("OPENAI_API_KEY", "fixture")
    (home / "config.yaml").write_text(json.dumps({
        "gateway": {"multiplex_profiles": False},
        "model": {"provider": "custom", "default": "gpt-4.1", "base_url": actor.base_url},
        "terminal": {"backend": "local", "cwd": str(home)}, "compression": {"enabled": False},
        "delegation": {"worktree_isolation": False, "max_spawn_depth": 3},
        "streaming": {"enabled": False}, "auxiliary": {"title_generation": {"enabled": False}},
    }))
    runner = GatewayRunner()
    authority = await initialize_session_authority(runner, profile_id=str(home), instance_id="tree", db=db)
    connection = AuthorityConnection(authority, SimpleNamespace(write=lambda _frame: True), {
        "user_id": "fixture-panel", "provider": "local", "profile_id": str(home),
        "instance_id": "tree", "native_bootstrap": True})
    assert "result" in await resume(connection)
    # Only the model boundary is scripted. Drive the real Panel route, claims and completion events.
    seen = {}
    replies = iter([_response("Started.")])
    main_inputs = []

    def model(self, payload, *args, **kwargs):
        if self._delegate_depth:
            seen[self._assignment_id] = json.dumps(payload["messages"], ensure_ascii=False)
            return _response(outputs[self._assignment_id])
        main_inputs.append(json.dumps(payload["messages"], ensure_ascii=False))
        return next(replies)

    monkeypatch.setattr(AIAgent, "_interruptible_api_call", model)
    monkeypatch.setattr(AIAgent, "_interruptible_streaming_api_call", model)
    submitted = await connection.dispatch({"id": 2, "method": "prompt.submit", "params": {
        "session_id": HOME_SESSION_ID, "submission_id": "launch", "text": "Prepare the lunch launch"}})
    assert "result" in submitted
    live = authority.sessions[HOME_SESSION_ID]
    await async_wait_until(lambda: live.task and live.task.done(), timeout=20, what="initial reply")
    set_session_vars(platform="agentready", session_key=live.route, chat_id=HOME_SESSION_ID, session_id=HOME_SESSION_ID)
    parent = plan(actor, "P", required_steps=["A", "B", "C"], revision="v1")
    common = dict(parent_assignment_id=parent, revision="v1")
    a = plan(actor, "A", step_key="A", criteria="\n".join(CRITERIA), **common)
    b, c = [plan(actor, key, step_key=key, depends_on=[a], **common) for key in "BC"]
    concept = {"options": ["Office lunch", "On the go", "Lunch box"], "chosen_name": "Office lunch",
               "positioning": "Delivered to teams", "rationale": "Names the audience", "decision_v1": "Office lunch v1"}
    schema = {"type": "object", "required": list(concept),
              "properties": {key: {"type": "string"} for key in concept}}
    schema["properties"]["options"] = {"type": "array", "items": {"type": "string"}}
    outputs = {a: json.dumps(concept), b: "Lunch at your desk", c: "Fast, fresh, affordable"}
    pending = [queue(actor, aid, key) for aid, key in [(b, "slogan"), (c, "benefits")]]
    call(actor, action="spawn", assignment_id=a,
         tasks=[{"goal": "Choose a name", "project": "concept", "output_schema": schema}])

    async def settled():
        await async_wait_until(lambda: not has_live_for_session(parent_session_id=HOME_SESSION_ID),
                               timeout=30, what="project settlement")

    await settled()
    with AssignmentStore(actor) as store:
        report = store.get(a)["report_id"]
        assert report and set(seen) == {a}
        with ProjectStore(actor) as projects:
            assert json.loads(projects.message(report)["result_json"])["schema_valid"] is True
        assert all(not wakes(db, entry["message_id"]) for entry in pending)

        def completion(mid):
            (raw,) = db._read_one("SELECT event_json FROM async_delegations WHERE delegation_id=?", (mid,))
            return json.loads(raw)

        def decision(aid, mid):
            return _response(args={"action": "assignment", "op": "close", "assignment_id": aid,
                                   "accept_report_id": mid, "reason": "verified", "evidence": outputs[aid]})

        replies = iter([decision(a, report), _response("NO_REPLY")])
        assert await runner._deliver_async_delegation_group([completion(report)]) is True
        await async_wait_until(lambda: live.task.done() and store.get(a)["accepted_id"] == report,
                               timeout=20, what="A accepted by main")
        assert any(f"report_id={report}" in prompt for prompt in main_inputs)
        for entry in pending:
            (event,) = wakes(db, entry["message_id"])
            await deliver(actor, event)
        await settled()
        events, decisions = [], []
        for aid in (b, c):
            assert concept["decision_v1"] in seen[aid]
            assert store.get(aid)["dependency_reports"] == [report]
            mid = store.get(aid)["report_id"]
            assert mid
            events.append(completion(mid))
            decisions.append(decision(aid, mid))
        final = " / ".join([concept["decision_v1"], outputs[b], outputs[c]])
        replies = iter([*decisions, _response(args={"action": "assignment", "op": "close", "assignment_id": parent,
                                                    "outcome": "done", "result": final}), _response(final)])
        assert await runner._deliver_async_delegation_group(events) is True
        await async_wait_until(lambda: live.task.done() and store.get(parent)["status"] == "done",
                               timeout=20, what="final delivery")
        assert store.get(parent)["missing_steps"] == []
        assert store.get(parent)["status"] == "done"
        finished_turn = live.task
        assert await runner._deliver_async_delegation_group(events) is not False
        assert live.task is finished_turn
        texts = [row.get("text") for row in history_page(db, HOME_SESSION_ID, home)["messages"]]
        assert texts.count(final) == 1
