"""Assignment-wide reservations across persistent project turns (AGE-67)."""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from tests.hermes_runtime.test_assignments import _actor
from tools.assignment_resources import effect, record_process, recover, valid_wake, worker
from tools.assignments import AssignmentStore, dispatch
from tools.delegate_project_store import ProjectStore, _transaction

pytest_plugins = ["tests.hermes_runtime.test_main_schedule_tools"]


@pytest.fixture
def actor(main_home):
    return _actor(main_home[1])


@pytest.mark.parametrize(("background", "expected"), [(None, True), (True, True), (False, False)])
def test_persistent_spawn_keeps_declared_wake_unless_explicitly_overridden(actor, monkeypatch, background, expected):
    from tools.delegate_tool import delegate_task
    monkeypatch.setattr("tools.delegate_projects._origin", lambda: {"wake": True})
    monkeypatch.setattr("tools.delegate_projects.recover_projects", lambda *_: [])
    options = {} if background is None else {"background": background}
    result = json.loads(delegate_task(goal="deliver", parent_agent=actor, **options))
    assert "projects" in result, result
    with _transaction() as conn:
        row = conn.execute("SELECT json_extract(origin_json,'$.wake') FROM delegated_project_messages").fetchone()
        assert bool(row[0]) is expected


def submit(actor, name, keys=("X",), **kwargs):
    with AssignmentStore(actor) as assignments:
        aid = assignments.open(resources=list(keys), title=f"deploy {name} to {keys}", **kwargs)["assignment_id"]
    with ProjectStore(actor) as store:
        store.assign = True
        project = store.create(name, name, "", assignment_id=aid)
        mid = store.enqueue(project, name, {"wake": True}, assignment_id=aid)
    return project, mid


def test_two_projects_one_stand(actor, tmp_path):
    projects = [submit(actor, name)[0] for name in ("H1", "H2")]
    start = Barrier(2)
    deployed = Barrier(2)
    stand = tmp_path / "stand"

    def deploy(project):
        with ProjectStore(actor) as store:
            start.wait(10)
            message = store.claim(project)
            if message:
                stand.write_text(message["content"])
            deployed.wait(10)
            if message:
                return message["content"], stand.read_text()

    with ThreadPoolExecutor(2) as pool:
        results = list(filter(None, pool.map(deploy, projects)))
    assert len(results) == 1, results
    assert results[0][0] == results[0][1]


def query(sql, *args):
    with _transaction() as conn:
        return conn.execute(sql, args).fetchall()


def holds():
    return dict(query("SELECT resource_key,ticket FROM assignment_resource_holds"))


def requests():
    return query("SELECT message_id,state,wait_key FROM assignment_resource_requests ORDER BY ticket")


def finish(store, project, message, summary="verified", status="completed"):
    assert store.settle(project, message, {"status": status, "summary": summary})


def test_ready_sets_are_fifo_without_partial_acquisition(actor):
    x, _ = submit(actor, "X")
    both, bm = submit(actor, "both", [" Y", "X", "Y "])
    y, ym = submit(actor, "Y", ["Y"])
    reverse, rm = submit(actor, "reverse", ["X", "Y"])
    z, _ = submit(actor, "Z", ["x"])
    with ProjectStore(actor) as store:
        first = store.claim(x)
        assert not store.claim(both)
        assert set(holds()) == {"X"}
        second = store.claim(y)
        assert second and not store.claim(reverse)
        assert store.claim(z)
        assert set(holds()) == {"X", "Y", "x"}
        finish(store, y, second)
        finish(store, x, first)
        assert (bm, "ready", None) in requests()
        assert not store.claim(reverse)
        third = store.claim(both)
        assert holds()["X"] == holds()["Y"]
        finish(store, both, third)
        assert store.claim(reverse)["message_id"] == rm
        assert ym not in dict(query("SELECT message_id,state FROM assignment_resource_requests"))


def test_open_contract(actor):
    args = {"action": "assignment", "op": "open", "title": "QA", "tracker_ref": "case"}
    for invalid in [None, "X", [" "], [1], ["a\nb"], ["\tstand"]]:
        assert "error" in json.loads(dispatch(actor, dict(args, resources=invalid)))
    assert not query("SELECT * FROM assignments")
    first = json.loads(dispatch(actor, dict(args, resources=[" Z", "X", "X "])))["assignment"]
    assert first["resources"] == ["X", "Z"]
    for extra in ({}, {"resources": ["Z", "X"]}):
        assert json.loads(dispatch(actor, dict(args, **extra)))["assignment"] == first
    assert "error" in json.loads(dispatch(actor, dict(args, resources=[])))
    assert "error" in json.loads(dispatch(actor, dict(args, op="update", resources=["Y"])))


def child(actor, msg):
    return _actor(actor._session_db, msg["subagent_id"], _delegate_depth=1, platform="subagent",
                  _assignment_id=msg["assignment_id"], _persistent_project_id=msg["subagent_id"],
                  _assignment_claim=msg["claim_token"], _delegation_id=msg["message_id"],
                  _resource_ticket=msg["resource_ticket"])


def wake(mid):
    events = query("SELECT event_json FROM async_delegations WHERE json_extract(event_json,"
                   "'$.mail_project_message_id')=? AND json_extract(event_json,'$.resource_ticket') IS NOT NULL", mid)
    assert len(events) == 1
    return json.loads(events[0][0])


def test_tool_operation_and_internal_step_fences(actor, main_home):
    from hermes_runtime.adapters.tool_operations import ToolOperationStore
    from tools.code_execution_runs import CodeRun

    store = ToolOperationStore(main_home[0])
    def admit(name, owner=None):
        return store.admit("session", name, name, "browser_click", {}, "desktop", "same", owner=owner)

    call, ok = admit("first")
    assert ok
    p, mid = submit(actor, "A", ["desktop", "workspace"])
    with ProjectStore(actor) as projects:
        assert projects.claim(p) is None
        assert requests() == [(mid, "queued", "desktop")]
        assert not holds()
        store.complete(call["operation_id"], "done")
        assert wake(mid)["resource_generation"] == 1
        msg = projects.claim(p)
        owner = child(actor, msg)
        denied, ok = admit("foreign")
        assert not ok and denied["reason"] == "resource_busy"
        assert "waiting_for" not in denied
        assert admit("first")[0]["state"] == "completed"
        op, ok = admit("second", owner)
        assert ok and op["resource_ticket"] == msg["resource_ticket"]
        store.defer(op["operation_id"])
        with effect(owner):
            run = CodeRun(owner.session_id, "pass")
            assert run.call("read_file", {}, lambda *_: "file") == "file"
            assert query("SELECT resource_ticket FROM tool_operations WHERE tool_name='read_file'") == [
                (msg["resource_ticket"],)]
        finish(projects, p, msg)
        assert requests() == [(mid, "draining", None)]
        with pytest.raises(ValueError, match="claim"):
            run.call("read_file", {}, lambda *_: pytest.fail("stale step"))
        store.complete(op["operation_id"], "ok")
        store.complete(op["operation_id"], "repeat")
        assert not holds()
        assert json.loads(store.get(op["operation_id"])["result_json"]) == "ok"


def test_repeated_wait_is_not_an_attempt_or_a_reason_to_ignore_a_sibling(actor):
    from hermes_runtime.adapters.assignments_turn import review_open_assignments
    from tools.assignments import assignment, finish_state

    first, _ = submit(actor, "A")
    with AssignmentStore(actor) as store:
        root = store.open(title="root", required_steps=["qa"])["assignment_id"]
    second, mid = submit(actor, "B", parent_assignment_id=root, step_key="qa")
    aid = second["assignment_id"]
    actor._touched_assignment_ids = {root, aid}
    with ProjectStore(actor) as projects, AssignmentStore(actor) as store:
        projects.claim(first)
        assert not projects.claim(second)
        query("UPDATE assignments SET idle_count=2,progressed=0 WHERE assignment_id IN (?,?)", root, aid)
        before = store.get(aid)
        assert before["wait_key"] == "X"
        assert before["pending_reason"] == "resource_busy"
        for _ in range(3):
            recover()
            assert not projects.claim(second)
            assert review_open_assignments(actor) is None
            with _transaction() as conn:
                assert finish_state(conn, assignment(conn, root)) == "wait"
        assert store.get(aid) == before
        assert store.get(root)["idle_count"] == 2
        assert not query("SELECT * FROM async_delegations")
        assert not query("SELECT * FROM agentready_inbox")
        assert not query("SELECT * FROM delegated_project_messages WHERE event_key LIKE 'continue:%'")
        sibling = store.open(title="review", parent_assignment_id=root)
        assert root in review_open_assignments(actor)
        assert actor._assignment_nudges == 1
        assert review_open_assignments(actor) is None
        store.close(sibling["assignment_id"], outcome="cancelled")
        query("UPDATE delegated_project_messages SET origin_json='{}' WHERE message_id=?", mid)
        with _transaction() as conn:
            assert finish_state(conn, assignment(conn, aid)) == "work"


@pytest.mark.parametrize("stage", ["queued", "ready", "delivered"])
def test_cancel_before_claim(actor, stage):
    p, _ = submit(actor, "A")
    b, mid = submit(actor, "B")
    c, cm = submit(actor, "C")
    with ProjectStore(actor) as projects, AssignmentStore(actor) as store:
        a = projects.claim(p)
        assert not projects.claim(b)
        assert not projects.claim(c)
        if stage != "queued":
            finish(projects, p, a)
            event = wake(mid)
            if stage == "delivered":
                query("UPDATE async_delegations SET delivery_state='delivered' WHERE delegation_id=?",
                      event["delegation_id"])
        store.close(b["assignment_id"], outcome="cancelled")
        if stage == "queued":
            finish(projects, p, a)
        else:
            with _transaction() as conn:
                assert not valid_wake(conn, event)
        recover()
        assert projects.message(mid)["state"] == "cancelled"
        assert not projects.claim(b)
        assert projects.claim(c)["message_id"] == cm
        assert not projects.claim(c)


def test_continuation_keeps_ticket_and_rejects_late_tool(actor):
    p, _ = submit(actor, "A")
    b, _ = submit(actor, "B")
    with ProjectStore(actor) as projects:
        a = projects.claim(p)
        old = child(actor, a)
        finish(projects, p, a, summary="")
        assert holds() == {"X": a["resource_ticket"]}
        assert not projects.claim(b)
        continuation = projects.claim(p)
        assert continuation["event_key"] == "continue:" + a["message_id"]
        assert continuation["resource_ticket"] == a["resource_ticket"]
        with pytest.raises(ValueError, match="claim"), effect(old):
            pytest.fail("stale token")
        assert not projects.settle(p, a, {"status": "failed"})
        projects.release(a)
        with effect(child(actor, continuation)):
            assert not projects.claim(b)
        finish(projects, p, continuation)
        assert projects.claim(b)


def test_cancel_while_two_tools_and_timeout_future_are_still_running(actor):
    from concurrent.futures import Future
    p, mid = submit(actor, "A")
    b, bm = submit(actor, "B")
    with ProjectStore(actor) as projects, AssignmentStore(actor) as store:
        a = projects.claim(p)
        owner = child(actor, a)
        barrier = Barrier(3)
        done = Future()
        owner._resource_future = done

        def run():
            from hermes_constants import set_hermes_home_override
            from pathlib import Path
            set_hermes_home_override(Path(actor._session_db.db_path).parent)
            with effect(owner):
                barrier.wait(15)
                barrier.wait(15)

        with ThreadPoolExecutor(2) as pool:
            with worker(owner):
                futures = [pool.submit(run) for _ in range(2)]
                barrier.wait(15)
                assert query("SELECT in_flight FROM assignment_resource_requests WHERE message_id=?", mid) == [(2,)]
                store.close(p["assignment_id"], outcome="cancelled")
                assert not projects.claim(b)
                barrier.wait(15)
            for future in futures:
                future.result()
        assert not projects.settle(p, a, {"status": "failed"})
        assert (mid, "draining", None) in requests()
        assert not projects.claim(b)
        done.set_result(None)
        assert wake(bm)
        assert projects.claim(b)


def test_replacement_does_not_inherit_the_old_claim(actor):
    from tools.delegate_projects import _enqueue_spawn
    p, _ = submit(actor, "A")
    aid = p["assignment_id"]
    with ProjectStore(actor) as store:
        old = store.claim(p)
        owner = child(actor, old)
        with worker(owner):
            for gen, name in enumerate(("B", "A"), 1):
                store.replace_generation = gen
                entry, = _enqueue_spawn(actor, store, [{"goal": name, "project": name}], {"wake": True}, aid)
                assert not store.claim(store.get(entry["subagent_id"]))
            assert holds() == {"X": old["resource_ticket"]}
            with pytest.raises(ValueError), effect(owner):
                pytest.fail("stale worker")
        new = store.claim(p)
        assert new["generation"] == 3 and new["resource_ticket"] != old["resource_ticket"]
        store.release(old)
        assert not store.settle(p, old, {"status": "failed"})
        assert holds() == {"X": new["resource_ticket"]}
        with effect(child(actor, new)):
            assert query("SELECT in_flight FROM assignment_resource_requests") == [(1,)]


@pytest.mark.parametrize("raw_first", [False, True])
@pytest.mark.parametrize("generation", [False, True])
def test_migrate_and_reopen_legacy_state(tmp_path, raw_first, generation):
    import sqlite3
    from hermes_runtime.adapters.inbox import HomeInbox
    from hermes_state import SessionDB
    from tools.async_delegation import _initialize_schema

    path = tmp_path / "state.db"
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE assignments(assignment_id TEXT PRIMARY KEY, parent_session_id TEXT NOT NULL,
                title TEXT,goal TEXT,tracker_ref TEXT, status TEXT, created_at REAL NOT NULL, updated_at REAL);
            INSERT INTO assignments VALUES('old','home','task','goal','tracker','active',1,1);
            CREATE UNIQUE INDEX idx_assignments_tracker ON assignments(parent_session_id,tracker_ref);
            CREATE TABLE tool_operations(operation_id TEXT PRIMARY KEY,state TEXT,delivered_at REAL);
            INSERT INTO tool_operations VALUES ('old','completed',1);
        """)
        if generation:
            conn.execute("ALTER TABLE assignments ADD COLUMN generation INTEGER NOT NULL DEFAULT 4")
            conn.execute("ALTER TABLE assignments ADD COLUMN parent_assignment_id TEXT")
        if raw_first:
            _initialize_schema(conn)
    conn.close()
    for _ in range(2):
        with SessionDB(db_path=path) as db:
            assert tuple(db._read_one("SELECT goal,resources_json,generation FROM assignments")) == (
                "goal", "[]", 4 if generation else 0)
        with HomeInbox(tmp_path).transaction() as db:
            assert db.execute("SELECT resource_ticket FROM tool_operations").fetchone()[0] is None
            indexes = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            assert "idx_assignments_tracker" not in indexes
            assert {"idx_tool_ticket", "idx_assignment_holds", "idx_assignments_step_tracker"} <= indexes
    with HomeInbox(tmp_path).transaction() as db:
        db.execute("INSERT INTO assignment_resource_requests(assignment_id,generation,message_id,state) "
                   "VALUES('old',1,'m','held')")
        db.execute("INSERT INTO assignment_resource_holds VALUES('X',1)")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO assignment_resource_holds VALUES('X',1)")


def test_declared_keys_only_for_explicit_resumable_executor(actor, monkeypatch):
    from tools.assignments import native_schema
    from tools.delegate_tool import DELEGATE_TASK_SCHEMA
    from tools.delegate_projects import _enqueue_spawn
    from run_agent import AIAgent

    monkeypatch.setattr("tools.delegate_tool._get_max_spawn_depth", lambda: 4)
    defs = native_schema(actor, [{"function": DELEGATE_TASK_SCHEMA}])
    fields = defs[0]["function"]["parameters"]["properties"]
    assert fields["resources"]["items"]["type"] == "string"
    opened = json.loads(AIAgent._dispatch_delegate_task(actor, dict(action="assignment", op="open",
                                                                   title="A", resources=["X"])))
    aid = opened["assignment"]["assignment_id"]
    with AssignmentStore(actor) as store:
        mid = store.open(title="middle", parent_assignment_id=aid)["assignment_id"]
        for parent in (aid, mid):
            with pytest.raises(ValueError, match="Nested"):
                store.open(title="bad", parent_assignment_id=parent, resources=["Y"])
    with ProjectStore(actor) as projects:
        tasks = [{"goal": "one"}]
        for batch, origin in [(tasks * 2, {"wake": True}), (tasks, {"wake": False})]:
            with pytest.raises(ValueError, match="persistent"):
                _enqueue_spawn(actor, projects, batch, origin, aid)
    assert "error" in json.loads(AIAgent._dispatch_delegate_task(
        actor, dict(action="spawn", goal="test", assignment_id=aid, ephemeral=True)))
    assert not query("SELECT * FROM delegated_project_messages")
    assert not query("SELECT * FROM delegated_projects")


def test_profiles_and_claim_identity(actor, tmp_path):
    from hermes_constants import set_hermes_home_override, reset_hermes_home_override
    from hermes_state import SessionDB

    p, _ = submit(actor, "one")
    with ProjectStore(actor) as store:
        msg = store.claim(p)
    for attr in ("_assignment_claim", "session_id", "_delegation_id", "_persistent_project_id", "_resource_ticket"):
        wrong = child(actor, msg)
        setattr(wrong, attr, -1 if attr == "_resource_ticket" else "wrong")
        with pytest.raises(ValueError), effect(wrong):
            pytest.fail("forged access")
    token = set_hermes_home_override(tmp_path)
    try:
        with pytest.raises(ValueError):
            ProjectStore(actor)
        with SessionDB(db_path=tmp_path / "state.db") as other:
            other.create_session(actor.session_id, source="gateway")
            other_actor = _actor(other)
            other_p, _ = submit(other_actor, "one")
            with ProjectStore(other_actor) as store:
                assert store.claim(other_p)
            with pytest.raises(ValueError), effect(child(actor, msg)):
                pytest.fail("wrong profile")
    finally:
        reset_hermes_home_override(token)
    assert holds() == {"X": msg["resource_ticket"]}


def test_real_dispatch_replays_only_addressed_input(actor, main_home, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from hermes_runtime.adapters.project_mail import dispatch_project_mail
    from run_agent import AIAgent
    from tests.tools.test_delegate_mail_live import _response
    from tests.waiting import wait_until

    home, db = main_home
    (home / "config.yaml").write_text(
        "terminal: {backend: local}\ndelegation: {worktree_isolation: false}\n"
        "compression: {enabled: false}\nauxiliary: {title_generation: {enabled: false}}\n")
    stand = home / "stand.txt"
    log = []

    def model(self, payload, *args, **kwargs):
        replies = [m["content"] for m in payload["messages"] if m["role"] == "tool"]
        log.append((self._assignment_id, self._delegation_id, self._resource_ticket, len(replies)))
        if not replies:
            response = _response(args={"path": str(stand), "content": "deployed H1"})
            response.choices[0].message.tool_calls[0].function.name = "write_file"
            return response
        if len(replies) == 1:
            from tools.delegate_tool_registry import steer_subagent
            assert stand.read_text() == "deployed H1"
            assert steer_subagent(self._persistent_project_id, "verify deployed H1")
            assert not projects.claim(competitor)
            response = _response(args={"path": str(stand)})
            response.choices[0].message.tool_calls[0].function.name = "read_file"
            return response
        assert "deployed H1" in replies[-1]
        assert "verify deployed H1" in json.dumps(payload["messages"])
        return _response("checked H1")

    monkeypatch.setattr(AIAgent, "_interruptible_api_call", model)
    monkeypatch.setattr(AIAgent, "_interruptible_streaming_api_call", model)
    main = AIAgent(model="gpt-4.1", provider="custom", base_url="http://127.0.0.1:9/v1", api_key="fixture",
                   api_mode="chat_completions", session_id=actor.session_id, session_db=db,
                   enabled_toolsets=["delegation", "file"], skip_context_files=True, load_soul_identity=False,
                   skip_memory=True, quiet_mode=True)
    tasks = []
    runner = SimpleNamespace(_session_db=db, _retain_background_task=tasks.append)
    monkeypatch.setattr("hermes_runtime.adapters.project_mail._project_owner", lambda *_: main)

    async def deliver():
        assert await dispatch_project_mail(runner, event, main.session_id)
        await asyncio.gather(*tasks)

    try:
        p, _ = submit(actor, "A")
        with ProjectStore(actor) as projects:
            a = projects.claim(p)
            aid = json.loads(main._dispatch_delegate_task(dict(action="assignment", op="open",
                                                               title="B", resources=["X"])))["assignment"]["assignment_id"]
            args = dict(action="spawn", tasks=[{"goal": "Check delivery", "project": "B"}], assignment_id=aid)
            result = json.loads(main._dispatch_delegate_task(args))
            entry, = result["projects"]
            mid = entry["message_id"]
            assert entry["status"] == "pending" and entry["wait_key"] == "X"
            assert entry["pending_reason"] == "resource_busy"
            assert not log and p["subagent_id"] not in json.dumps(entry)
            assert json.loads(main._dispatch_delegate_task(args))["projects"][0]["message_id"] == mid
            competitor, _ = submit(actor, "C")
            finish(projects, p, a)
            event = wake(mid)
            query("UPDATE async_delegations SET delivery_state='delivered' WHERE delegation_id=?", event["delegation_id"])
            recover()
            assert wake(mid)["delegation_id"] == event["delegation_id"]
            asyncio.run(deliver())
            wait_until(lambda: projects.message(mid)["state"] == "completed", timeout=15, what="reserved child")
            tasks.clear()
            asyncio.run(deliver())
            assert not tasks
            assert log == [(aid, mid, event["resource_ticket"], i) for i in range(3)]
            assert not holds()
            assert projects.claim(competitor)
            assert query("SELECT COUNT(*) FROM messages WHERE platform_message_id=?", mid) == [(1,)]
            assert query("SELECT report_id FROM assignments WHERE assignment_id=?", aid) == [(mid,)]
    finally:
        main.close()


def test_dead_before_dispatch_keeps_priority_and_never_reexecutes_saved_answer(actor):
    from tools.delegate_projects import recover_project_work
    p, mid = submit(actor, "A")
    second, sm = submit(actor, "B")
    with ProjectStore(actor) as projects:
        first = projects.claim(p)
        assert not projects.claim(second)
        ticket = holds()["X"]
        for _ in range(2):
            recover()
            assert not projects.claim(p)
            assert not projects.claim(second)
        query("UPDATE assignment_resource_requests SET owner_started_at=1 WHERE ticket=?", ticket)
        recover()
        assert holds() == {"X": ticket}
        assert wake(mid)["resource_ticket"] == ticket
        again = projects.claim(p)
        assert again["claim_token"] != first["claim_token"]
        with effect(child(actor, again)):
            assert not projects.claim(second)
        sid = p["session_id"]
        db = actor._session_db
        db.create_session(sid, source="delegate", parent_session_id=actor.session_id,
                          model_config={"_delegate_from": actor.session_id})
        db.append_message(sid, "user", "A", platform_message_id=mid)
        db.append_message(sid, "assistant", "already done", finish_reason="stop")
        query("UPDATE assignment_resource_requests SET owner_started_at=1 WHERE ticket=?", ticket)
        recover()
        recover_project_work(actor, {p["subagent_id"]})
        result = json.loads(projects.message(mid)["result_json"])
        assert result["recovered"] and result["summary"] == "already done"
        assert projects.claim(second)["message_id"] == sm


def test_unknown_liveness_diagnosed_once_then_actual_death(actor, monkeypatch):
    p, mid = submit(actor, "A")
    b, _ = submit(actor, "B")
    with ProjectStore(actor) as projects:
        a = projects.claim(p)
        with effect(child(actor, a)):
            assert not projects.claim(b)
        with monkeypatch.context() as patch:
            patch.setattr("tools.async_delegation._owner_liveness", lambda: None)
            for _ in range(2):
                recover()
                assert requests()[0] == (mid, "draining", None)
                assert not projects.claim(b)
            assert len(query("SELECT * FROM agentready_inbox")) == 1
        query("UPDATE assignment_resource_requests SET owner_started_at=1 WHERE message_id=?", mid)
        recover()
        assert projects.message(mid)["state"] == "failed"
        assert projects.claim(b)
        assert not projects.claim(p)
        assert len(query("SELECT * FROM agentready_inbox")) == 1


def test_delivery_budget_passes_priority_to_next_ready(actor):
    from tools.async_delegation import _MAX_DELIVERY_ATTEMPTS
    p, _ = submit(actor, "A")
    b, bm = submit(actor, "B")
    c, cm = submit(actor, "C")
    with ProjectStore(actor) as projects:
        a = projects.claim(p)
        assert not projects.claim(b)
        assert not projects.claim(c)
        finish(projects, p, a)
        event = wake(bm)
        query("UPDATE async_delegations SET delivery_state='delivered',delivery_attempts=? WHERE delegation_id=?",
              _MAX_DELIVERY_ATTEMPTS, event["delegation_id"])
        recover()
        recover()
        assert projects.message(bm)["state"] == "failed"
        assert len(query("SELECT * FROM agentready_inbox")) == 1
        assert not projects.claim(b)
        assert projects.claim(c)["message_id"] == cm


def test_pending_and_held_across_ancestor_pause_resume(actor):
    with AssignmentStore(actor) as store:
        parent = store.open(title="parent")["assignment_id"]
        p, _ = submit(actor, "A", parent_assignment_id=parent)
        b, bm = submit(actor, "B", parent_assignment_id=parent)
        c, _ = submit(actor, "C", parent_assignment_id=parent)
        store.pause(c["assignment_id"])
        with ProjectStore(actor) as projects:
            a = projects.claim(p)
            owner = child(actor, a)
            with worker(owner):
                assert not projects.claim(b)
                before = query("SELECT ticket FROM assignment_resource_requests WHERE message_id=?", bm)[0][0]
                store.pause(parent)
                assert len(requests()) == 1
                store.resume(parent)
                assert not projects.claim(b)
                with pytest.raises(ValueError), effect(owner):
                    pytest.fail("pause revoked previous token")
            finish(projects, p, a)
            assert store.get(p["assignment_id"])["report_id"] == a["message_id"]
            assert wake(bm)["resource_ticket"] > before
            assert projects.claim(b)
            assert not projects.claim(c)
            store.close(parent, outcome="cancelled")
            assert projects.message(bm)["state"] == "cancelled"


def test_timer_keeps_hold_until_expiry(actor, monkeypatch):
    timer = [{"id": "check"}]
    monkeypatch.setattr(AssignmentStore, "_active_cron_jobs", staticmethod(lambda _: timer))
    p, _ = submit(actor, "A")
    b, _ = submit(actor, "B")
    with ProjectStore(actor) as store:
        a = store.claim(p)
        finish(store, p, a)
        recover()
        assert not store.claim(b)
        timer.clear()
        recover()
        assert store.claim(b)
        assert len(query("SELECT * FROM agentready_inbox")) == 1


@pytest.mark.parametrize("handoff", [True, False])
def test_background_handoff_and_missing_checkpoint(actor, monkeypatch, handoff):
    from types import SimpleNamespace
    from tools.process_registry import process_registry

    p, _ = submit(actor, "A")
    b, _ = submit(actor, "B")
    with ProjectStore(actor) as store:
        a = store.claim(p)
        proc = SimpleNamespace(id="proc_test", owner_task_id=p["subagent_id"], exited=False)
        owner = child(actor, a)
        with worker(owner), effect(owner):
            if handoff:
                record_process(proc.id)
                proc.owner_task_id = "parent"
            else:
                monkeypatch.setattr(process_registry, "running_owned_by",
                                    lambda task: [proc] if task == proc.owner_task_id and not proc.exited else [])
        finish(store, p, a)
        monkeypatch.setattr(process_registry, "get", lambda _: None)
        recover()
        assert not store.claim(b)
        monkeypatch.setattr(process_registry, "get", lambda _: proc)
        recover()
        assert not store.claim(b)
        proc.exited = True
        recover()
        assert store.claim(b)


def test_another_process_dies_after_claim_before_child(actor):
    import os
    from pathlib import Path
    import subprocess
    import sys

    p, pm = submit(actor, "A")
    b, _ = submit(actor, "B")
    script = """
import sys
from types import SimpleNamespace
from hermes_state import SessionDB
from tools.delegate_project_store import ProjectStore
with SessionDB() as db, ProjectStore(SimpleNamespace(_session_db=db, session_id=sys.argv[1])) as store:
    message = store.claim(store.get(sys.argv[2]))
    print(message['claim_token'], flush=True)
    sys.stdin.readline()
"""
    home = Path(actor._session_db.db_path).parent
    with subprocess.Popen([sys.executable, "-c", script, actor.session_id, p["subagent_id"]],
                          env={**os.environ, "HERMES_HOME": str(home)}, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as process, ProjectStore(actor) as store:
        try:
            token = process.stdout.readline().strip()
            assert token and store.message(pm)["claim_token"] == token
            prior = holds()
            recover()
            assert not store.claim(b)
            assert not store.claim(p)
        finally:
            process.kill()
            process.wait(timeout=10)
        recover()
        assert holds() == prior
        assert not store.claim(b)
        recovered = store.claim(p)
        assert recovered["claim_token"] != token
        finish(store, p, recovered)
        assert store.claim(b)


def test_late_operation_completion_after_loss(actor, main_home):
    from hermes_runtime.adapters.tool_operations import ToolOperationStore
    p, mid = submit(actor, "A")
    b, _ = submit(actor, "B")
    operations = ToolOperationStore(main_home[0])
    with ProjectStore(actor) as projects:
        msg = projects.claim(p)
        owner = child(actor, msg)
        call, admitted = operations.admit(owner.session_id, "uid", "call", "deploy", {}, "X", "group",
                                           internal=True, owner=owner)
        assert admitted
        query("UPDATE tool_operations SET owner_birth=1")
        query("UPDATE assignment_resource_requests SET owner_started_at=1 WHERE message_id=?", mid)
        operations.recover()
        recover()
        assert operations.get(call["operation_id"])["state"] == "outcome_unknown"
        assert not projects.claim(b)
        assert not projects.claim(p)
        assert requests()[0] == (mid, "draining", None)
        assert query("SELECT reason FROM assignment_resource_requests WHERE message_id=?", mid)[0][0]
        operations.complete(call["operation_id"], "confirmed stopped", failed=True)
        assert projects.claim(b)
        assert projects.message(mid)["state"] == "failed"
        operations.complete(call["operation_id"], "duplicate")
        assert operations.get(call["operation_id"])["state"] == "failed"


def test_rejected_before_start_yields_without_inventing_new_wakes(actor):
    p, pm = submit(actor, "A")
    b, _ = submit(actor, "B")
    with ProjectStore(actor) as store:
        a = store.claim(p)
        assert not store.claim(b)
        store.release(a)
        assert not holds()
        assert store.message(pm)["state"] == "pending"
        assert not store.claim(p)
        second = store.claim(b)
        finish(store, b, second, status="failed")
        event = wake(pm)
        for _ in range(2):
            recover()
            msg = store.claim(p)
            assert msg["resource_ticket"] == a["resource_ticket"]
            store.release(msg)
            assert not holds()
            assert wake(pm) == event


def test_recheck_at_authorized_dispatch_blocks_cancelled_tool(actor, monkeypatch):
    from agent import tool_executor
    from types import SimpleNamespace
    p, _ = submit(actor, "A")
    with ProjectStore(actor) as projects, AssignmentStore(actor) as store:
        a = projects.claim(p)
        owner = child(actor, a)
        owner._tool_guardrails = SimpleNamespace(before_call=lambda *_: SimpleNamespace(allows_execution=True))
        ref = SimpleNamespace(name="terminal", args={"command": "date"}, task_id="test", call_id="c")
        monkeypatch.setattr("agent.terminal_approval_batch.prepare_current_terminal",
                            lambda _: store.close(p["assignment_id"], outcome="cancelled"))
        monkeypatch.setattr(tool_executor, "_pre_tool_block", lambda *_: (None, ref.args))
        with pytest.raises(ValueError, match="claim"):
            tool_executor._dispatch_authorized_once(owner, SimpleNamespace(), ref, scope_block=None, display_index=None,
                execute=lambda *_: pytest.fail("revoked action"), begin_execution=lambda _: None, authorization_gate=None)
        assert query("SELECT in_flight FROM assignment_resource_requests") == [(0,)]


def test_detached_nested_result_goes_only_to_immediate_issuer(actor):
    from tests.hermes_runtime.test_assignments import _claim_child
    from tools.delegate_mail_work import prepare_result_mail
    from tools.delegate_projects import _SyncJoin, _enqueue_spawn, _dispatch_origin

    p, _ = submit(actor, "stand")
    with AssignmentStore(actor) as assignments, ProjectStore(actor) as projects:
        owner = projects.claim(p)
        root = assignments.open(title="review")["assignment_id"]
        parent, _, _ = _claim_child(actor, root, "orchestrator")
        with AssignmentStore(parent) as children, ProjectStore(parent) as store:
            aid = children.open(title="QA", resources=["X"])["assignment_id"]
            origin = _dispatch_origin(parent, False)
            entry, = _enqueue_spawn(parent, store, [{"goal": "QA"}], origin, aid)
            project = store.get(entry["subagent_id"])
            join = _SyncJoin()
            assert not store.claim(project)
            assert not join.close()
            finish(projects, p, owner)
            mid = entry["message_id"]
            event = wake(mid)
            assert event["project_mail_root"] == actor.session_id
            msg = store.claim(project)
            result = {"status": "completed", "summary": "ready", "session_id": project["session_id"]}
            envelope = prepare_result_mail(parent, project, msg, result)
            assert store.settle(project, msg, result, sync_join=join, result_envelope=envelope)
            assert not store.settle(project, msg, result, sync_join=join, result_envelope=envelope)
            recover()
            assert query("SELECT target_session_id FROM delegation_mail WHERE event_key=?", "result:" + mid) == [
                (parent.session_id,)]
            assert not query("SELECT * FROM agentready_inbox")


def test_same_generation_send_during_wait_and_compression(actor):
    from tools.delegate_projects import _enqueue_send
    p, _ = submit(actor, "A")
    second, sm = submit(actor, "B")
    with ProjectStore(actor) as projects:
        a = projects.claim(p)
        owner = child(actor, a)
        with effect(owner):
            assert not projects.claim(second)
        db = actor._session_db
        db.create_session(owner.session_id, source="delegate", parent_session_id=actor.session_id,
                          model_config={"_delegate_from": actor.session_id})
        db.create_session("compact", source="delegate", parent_session_id=owner.session_id)
        owner.session_id = "compact"
        with effect(owner):
            assert not projects.claim(second)
        entry, = _enqueue_send(actor, projects, second["subagent_id"], "follow-up", {"wake": True},
                               "event", second["assignment_id"])
        assert entry["message_id"] != sm
        assert len(requests()) == 2
        finish(projects, p, a)
        original = projects.claim(second)
        assert original["message_id"] == sm
        finish(projects, second, original)
        follow = projects.claim(second)
        assert follow["message_id"] == entry["message_id"]
        assert follow["resource_ticket"] == original["resource_ticket"]
        finish(projects, second, follow)
        assert not holds()


def test_pause_project_archive_and_failed_close(actor):
    p, _ = submit(actor, "first")
    b, mid = submit(actor, "second")
    with ProjectStore(actor) as projects, AssignmentStore(actor) as assignments:
        a = projects.claim(p)
        assert not projects.claim(b)
        with pytest.raises(ValueError):
            assignments.close(p["assignment_id"])
        assert holds() == {"X": a["resource_ticket"]}
        projects.pause(b["subagent_id"])
        finish(projects, p, a)
        assert not requests()
        projects.pause(b["subagent_id"], False)
        assert wake(mid)
        projects.pause(b["subagent_id"], archive=True)
        assert projects.message(mid)["state"] == "cancelled"
        assert not projects.claim(b)
        assert not requests()


def test_late_release_after_technical_settle_cannot_discard_the_reserved_interval(actor, monkeypatch):
    monkeypatch.setattr(AssignmentStore, "_active_cron_jobs", staticmethod(lambda _: [{"id": "still-due"}]))
    p, _ = submit(actor, "A")
    second, _ = submit(actor, "B")
    with ProjectStore(actor) as store:
        first = store.claim(p)
        finish(store, p, first)
        assert not store.claim(second)
        store.release(first)
        recover()
        assert holds() == {"X": first["resource_ticket"]}
        assert not store.claim(second)


def test_crash_before_wake_recovers_once_with_two_consumers(actor, monkeypatch):
    p, _ = submit(actor, "A")
    second, mid = submit(actor, "B")

    def unavailable(*args, **kwargs):
        raise OSError("publication unavailable")

    with ProjectStore(actor) as store:
        first = store.claim(p)
        assert not store.claim(second)
        with monkeypatch.context() as patch:
            patch.setattr("tools.delegate_project_recovery.publish_wakeup", unavailable)
            finish(store, p, first)
        assert requests() == [(mid, "ready", None)]
        assert not query("SELECT * FROM async_delegations")
    start = Barrier(2)

    def consume(_):
        with ProjectStore(actor) as projects:
            recover()
            start.wait(15)
            return projects.claim(second)

    with ThreadPoolExecutor(2) as pool:
        only, = filter(None, pool.map(consume, range(2)))
    assert only["message_id"] == mid
    assert wake(mid)["resource_ticket"] == only["resource_ticket"]


def test_rejected_continuation_does_not_yield_stand_mid_verification(actor):
    p, _ = submit(actor, "deploy")
    other, _ = submit(actor, "competitor")
    with ProjectStore(actor) as store:
        first = store.claim(p)
        with effect(child(actor, first)):
            assert not store.claim(other)
        finish(store, p, first, summary="")
        for _ in range(2):
            continuation = store.claim(p)
            store.release(continuation)  # pool full before verification could run
            recover()
            assert holds() == {"X": first["resource_ticket"]}
            assert not store.claim(other)
        verify = store.claim(p)
        assert verify["message_id"] == continuation["message_id"]
        finish(store, p, verify)
        assert store.claim(other)


def test_dispatch_exception_returns_unstarted_input_to_queue(actor, monkeypatch):
    from types import SimpleNamespace
    from tools.delegate_projects import _recover_project

    p, mid = submit(actor, "A")
    second, _ = submit(actor, "B")
    closed = []

    def fail(**_):
        raise RuntimeError("pool unavailable")

    monkeypatch.setattr("tools.async_delegation.dispatch_async_delegation", fail)
    fake = SimpleNamespace(model="test", close=lambda: closed.append(mid))
    monkeypatch.setattr("tools.delegate_projects._build_child", lambda *_: (fake, "goal"))
    with ProjectStore(actor) as store:
        with pytest.raises(RuntimeError, match="pool unavailable"):
            _recover_project(actor, store, p)
        assert store.message(mid)["state"] == "pending"
        assert not holds() and closed == [mid]
        assert store.claim(second)


def test_foreign_sweep_cannot_revoke_live_worker_for_missing_local_process(actor, monkeypatch):
    from tools.process_registry import process_registry

    p, _ = submit(actor, "A")
    other, _ = submit(actor, "B")
    with ProjectStore(actor) as store:
        msg = store.claim(p)
        owner = child(actor, msg)
        with worker(owner):
            with effect(owner):
                record_process("proc_owned_elsewhere")
            monkeypatch.setattr(process_registry, "get", lambda _: None)
            recover()
            with effect(owner):
                assert not store.claim(other)
            assert not query("SELECT * FROM agentready_inbox")
        finish(store, p, msg)
        recover()
        assert not store.claim(other)
        assert len(query("SELECT * FROM agentready_inbox")) == 1


def test_recover_recorded_mail_answer_after_ack_before_settle(actor):
    from tools.delegate_projects import recover_project_work
    from tools.delegate_mail_work import ensure_mail_input, stage_mail_input
    from tools.delegate_mail_store import MailStore

    p, _ = submit(actor, "A")
    db, sid = actor._session_db, p["session_id"]
    db.create_session(sid, source="delegate", parent_session_id=actor.session_id,
                      model_config={"_delegate_from": actor.session_id})
    with ProjectStore(actor) as store, MailStore(actor) as mail:
        finish(store, p, store.claim(p))
        query("UPDATE assignments SET accepted_id=report_id")
        mail_id = mail.send(sid, "verify", "verify-once")["message_id"]
        mid = ensure_mail_input(actor, store, p, mail_id=mail_id)
        msg = store.claim(p)
        assert msg and msg["message_id"] == mid
        owner = child(actor, msg)
        text, metadata = stage_mail_input(owner, msg, [])
        with effect(owner):
            db.append_message(sid, "user", text, platform_message_id=mid, display_kind="agent_message",
                              display_metadata=metadata)
            db.append_message(sid, "assistant", "verified", finish_reason="stop")
        mail.acknowledge_recorded()
        assert query("SELECT delivered_at IS NOT NULL FROM delegation_mail WHERE message_id=?", mail_id) == [(1,)]
        query("UPDATE assignment_resource_requests SET owner_started_at=1 WHERE message_id=?", mid)
        recover()
        recover_project_work(actor, {p["subagent_id"]})
        assert store.message(mid)["state"] == "completed"
        assert json.loads(store.message(mid)["result_json"])["recovered"]
        assert not holds()


def test_stopped_issuer_cannot_block_ready_competitor(actor):
    from tests.hermes_runtime.test_assignments import _claim_child
    from tools.delegate_projects import _enqueue_spawn, _dispatch_origin

    p, _ = submit(actor, "stand")
    with AssignmentStore(actor) as assignments, ProjectStore(actor) as projects:
        owner = projects.claim(p)
        root = assignments.open(title="review")["assignment_id"]
        parent, _, _ = _claim_child(actor, root, "orchestrator")
        with AssignmentStore(parent) as children, ProjectStore(parent) as store:
            aid = children.open(title="QA", resources=["X"])["assignment_id"]
            entry, = _enqueue_spawn(parent, store, [{"goal": "QA"}], _dispatch_origin(parent, False), aid)
            project = store.get(entry["subagent_id"])
            assert not store.claim(project)
            other, _ = submit(actor, "competitor")
            projects.pause(parent._persistent_project_id)
            finish(projects, p, owner)
            second = projects.claim(other)
            assert second
            projects.pause(parent._persistent_project_id, False)
            finish(projects, other, second)
            assert wake(entry["message_id"])
            assert store.claim(project)


def test_finish_check_waits_for_reserved_continuation_before_claim(actor):
    from hermes_runtime.adapters.assignments_turn import review_open_assignments

    p, _ = submit(actor, "deploy")
    aid = p["assignment_id"]
    actor._touched_assignment_ids = {aid}
    with ProjectStore(actor) as store:
        first = store.claim(p)
        finish(store, p, first, summary="")
        assert holds() and query("SELECT message_id FROM delegated_project_messages WHERE state='pending'")
        assert review_open_assignments(actor) is None


def test_sweep_interrupts_exact_local_claim_revoked_by_another_process(actor, monkeypatch):
    p, _ = submit(actor, "A")
    second, _ = submit(actor, "B")
    interrupted = []
    with ProjectStore(actor) as store:
        msg = store.claim(p)
        with worker(child(actor, msg)):
            # Another process committed cancellation and cannot reach this local registry.
            query("UPDATE assignment_resource_requests SET state='draining' WHERE ticket=?", msg["resource_ticket"])
            monkeypatch.setattr("tools.delegate_tool_registry.interrupt_subagent",
                                lambda sid, *, claim: interrupted.append((sid, claim)))
            recover()
            assert interrupted == [(p["subagent_id"], msg["claim_token"])]
            assert not store.claim(second)
        assert store.claim(second)


def test_lost_continuation_returns_work_to_issuer_once(actor):
    p, _ = submit(actor, "A")
    second, _ = submit(actor, "B")
    with ProjectStore(actor) as store:
        first = store.claim(p)
        finish(store, p, first, summary="")
        query("UPDATE delegated_project_messages SET state='cancelled' WHERE event_key=?",
              "continue:" + first["message_id"])
        recover()
        recover()
        assert store.claim(second)
        assert len(query("SELECT * FROM agentready_inbox WHERE message_id LIKE 'reservation-%'")) == 1


def test_dependencies_gate_resource_queue_and_freeze_only_at_claim(actor):
    from tests.hermes_runtime.test_assignment_dependencies import ROUTE, accept, plan, wakes
    from tests.hermes_runtime.test_assignments import _claim_child, _settle_report
    from tools.delegate_projects import _enqueue_spawn

    source = plan(actor, "source")
    aid = plan(actor, "dependent", depends_on=[source], resources=["X"])
    with ProjectStore(actor) as projects, AssignmentStore(actor) as assignments:
        entry, = _enqueue_spawn(actor, projects, [{"project": "D", "goal": "deploy"}], ROUTE, aid)
        mid = entry["message_id"]
        project = projects.get(entry["subagent_id"])
        _, executor, message = _claim_child(actor, source, "source")
        report = _settle_report(actor, executor, message, "ready")
        recover()
        assert not projects.claim(project)
        assert not requests() and not holds() and not wakes(actor._session_db, mid)
        other, _ = submit(actor, "other")
        first = projects.claim(other)
        accept(actor, source, report)
        assert not projects.claim(project)
        assert assignments.get(aid)["pending_reason"] == "resource_busy"
        assert json.loads(projects.message(mid)["dependency_start_json"])["inputs"] is None
        assert not wakes(actor._session_db, mid)
        finish(projects, other, first)
        event, = wakes(actor._session_db, mid)
        claimed = projects.claim(project)
        assert holds() == {"X": event["resource_ticket"]} == {"X": claimed["resource_ticket"]}
        assert json.loads(claimed["dependency_start_json"])["inputs"]
        assert not projects.claim(project)


def test_resource_wake_follows_new_issuer_of_prepared_dependency(actor, monkeypatch):
    from tests.hermes_runtime.test_assignment_dependencies import ROUTE, change, plan
    from tests.hermes_runtime.test_assignments import _claim_child
    from tools.delegate_projects import _enqueue_spawn

    monkeypatch.setattr("tools.delegate_tool._get_max_spawn_depth", lambda: 3)
    root = plan(actor, "group")
    source = plan(actor, "source", parent_assignment_id=root)
    aid = plan(actor, "deploy", parent_assignment_id=root, depends_on=[source], resources=["X"])
    with ProjectStore(actor) as projects:
        entry, = _enqueue_spawn(actor, projects, [{"project": "D", "goal": "deploy"}], ROUTE, aid)
    owner, _, _ = _claim_child(actor, root, "new-owner")
    change(owner, "close", assignment_id=source, result="OK")
    event = wake(entry["message_id"])
    assert event["project_mail_root"] == actor.session_id
    with ProjectStore(owner) as projects:
        claimed = projects.claim(projects.get(entry["subagent_id"]))
        assert claimed["resource_ticket"] == event["resource_ticket"]
        assert json.loads(claimed["origin_json"])["mail_results"]
