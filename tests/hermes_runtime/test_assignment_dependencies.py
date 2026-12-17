"""Assignment dependencies through managed dispatch and the durable project inbox."""

import json
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from itertools import permutations
from threading import Barrier
from types import SimpleNamespace

import pytest

from gateway.session_context import clear_session_vars, set_session_vars
from hermes_runtime.sessions import HOME_SESSION_ID
from run_agent import AIAgent
from tests.hermes_runtime.test_assignments import (
    _actor,
    _claim_child,
    _send_claim,
    _settle_report,
)
from tools.assignments import AssignmentStore, assignment, finish_state
from tools.delegate_mail_store import MailStore
from tools.delegate_project_recovery import publish_recovery_wakeups
from tools.delegate_project_store import ProjectStore, _transaction
from tools.delegate_projects import _enqueue_spawn

pytest_plugins = ["tests.hermes_runtime.test_main_schedule_tools"]


def call(actor, **args):
    return json.loads(AIAgent._dispatch_delegate_task(actor, args))


def change(actor, op, **args):
    response = call(actor, action="assignment", op=op, **args)
    assert response.get("success"), response
    return response["assignment"]


def plan(actor, title, **args):
    return change(actor, "open", title=title, **args)["assignment_id"]


def test_plan(main_home):
    actor = _actor(main_home[1])
    a = plan(actor, "A")
    d = change(actor, "open", title="D", depends_on=[a])
    assert d["dependency_state"] == "unprepared"
    assert d["depends_on"] == [a]


ROUTE = {"session_key": "home", "wake": True, "platform": "telegram", "chat_id": "42"}


@pytest.fixture
def actor(main_home):
    home, db = main_home
    (home / "config.yaml").write_text(
        "terminal: {backend: local}\ndelegation: {worktree_isolation: false, max_spawn_depth: 3}\n"
        "compression: {enabled: false}\nauxiliary: {title_generation: {enabled: false}}\n"
    )
    tokens = set_session_vars(platform="telegram", session_key="home", chat_id="42", session_id=HOME_SESSION_ID)
    try:
        yield _actor(
            db,
            model="gpt-4.1",
            provider="custom",
            api_key="test-only",
            api_mode="chat_completions",
            base_url="http://127.0.0.1:9/v1",
        )
    finally:
        clear_session_vars(tokens)


def spawn(actor, aid, key, **options):
    return call(actor, action="spawn", tasks=[{"goal": key, "project": key}], assignment_id=aid, **options)


def queue(actor, aid, key, **options):
    response = spawn(actor, aid, key, **options)
    assert "projects" in response, response
    (entry,) = response["projects"]
    assert entry["status"] == "pending" and entry["pending_reason"] == "assignment_dependencies"
    return entry


def wakes(db, mid):
    return [
        json.loads(r[0])
        for r in db._read_all(
            "SELECT event_json FROM async_delegations WHERE json_extract(event_json,'$.mail_project_message_id')=?",
            (mid,),
        )
    ]


def accept(actor, aid, mid, op="update"):
    return change(actor, op, assignment_id=aid, accept_report_id=mid, reason="private reason", evidence="proof")


def parallel(*actions):
    barrier = Barrier(len(actions))

    def run(action):
        barrier.wait(15)
        return action()

    with ThreadPoolExecutor(len(actions)) as pool:
        futures = [pool.submit(copy_context().run, run, action) for action in actions]
        return [f.result(timeout=30) for f in futures]


@pytest.mark.parametrize("completion", list(permutations("ABC")))
@pytest.mark.parametrize("approval", list(permutations("ABC")))
def test_all_orders(actor, completion, approval):
    ids = {key: plan(actor, key, revision="H1") for key in "ABC"}
    d = plan(actor, "D", depends_on=list(ids.values()))
    e = plan(actor, "E", depends_on=[d])
    first, last = queue(actor, d, "comparison"), queue(actor, e, "strategy")
    active = {key: _claim_child(actor, ids[key], key) for key in ids}
    reports = {}
    with ProjectStore(actor) as projects, AssignmentStore(actor) as store:
        p = projects.get(first["subagent_id"])
        q = projects.get(last["subagent_id"])
        assert not projects.claim(p)
        for key in completion:
            _, worker, message = active[key]
            reports[key] = _settle_report(actor, worker, message, "public-" + key)
        assert not store.activity(d)["running_workers"]
        for index, key in enumerate(approval):
            assert not projects.claim(p)
            assert not wakes(actor._session_db, first["message_id"])
            assert store.get(d)["facts"] == "[]"
            accept(actor, ids[key], reports[key], "close" if index == 1 else "update")
        assert len(wakes(actor._session_db, first["message_id"])) == 1
        assert store.get(d)["dependency_state"] == "ready"
        message = projects.claim(p)
        snapshot = json.loads(message["dependency_start_json"])["inputs"]
        assert [r["assignment_id"] for r in snapshot] == sorted(ids.values())
        assert {r["accepted_id"] for r in snapshot} == set(reports.values())
        assert all(r["revision"] == "H1" and r["evidence"] == "proof" for r in snapshot)
        assert not projects.claim(p) and not projects.claim(q)
        mid = _settle_report(actor, p, message, "comparison only")
        assert not projects.claim(q)
        accept(actor, d, mid)
        (result,) = json.loads(projects.claim(q)["dependency_start_json"])["inputs"]
        assert result["assignment_id"] == d and result["summary"] == "comparison only"


def test_replay_release_revision_and_races(actor):
    a, b = plan(actor, "A"), plan(actor, "B")
    d = plan(actor, "D", depends_on=[a, b])
    entry = queue(actor, d, "D")
    assert queue(actor, d, "D") == entry
    assert "error" in spawn(actor, d, "different")
    with ProjectStore(actor) as projects, AssignmentStore(actor) as store:
        p = projects.get(entry["subagent_id"])
        store.update(d, revision="H2", depends_on=[b, a])
        assert projects.message(entry["message_id"])["revision"] == "H2"
        parallel(
            lambda: change(actor, "close", assignment_id=a, result="one"),
            lambda: change(actor, "close", assignment_id=b, result="two"),
        )
        assert len(wakes(actor._session_db, entry["message_id"])) == 1
        claims = parallel(lambda: projects.claim(p), lambda: projects.claim(p))
        (claim,) = [c for c in claims if c]
        with pytest.raises(ValueError):
            store.update(d, depends_on=[])
        projects.release(claim)
        with pytest.raises(ValueError):
            store.update(d, depends_on=[])
        retry = projects.claim(p)
        assert retry["dependency_start_json"] == claim["dependency_start_json"]
        assert not projects.settle(p, claim, {"status": "completed", "summary": "obsolete"})
        assert retry["message_id"] == claim["message_id"]


def test_atomic_edits_and_mixed_cycles(actor):
    a = plan(actor, "A")
    d = plan(actor, "D", depends_on=[a], tracker_ref="issue")
    e = plan(actor, "E", depends_on=[d])
    child = plan(actor, "child", parent_assignment_id=a)
    assert plan(actor, "again", tracker_ref="issue") == d
    assert "error" in call(actor, action="assignment", op="open", tracker_ref="issue", title="D", depends_on=[])
    for bad in (None, a, ["project-" + "0" * 32], [""], [a, a], [d], [e], ["asgn-" + "0" * 32]):
        with AssignmentStore(actor) as store:
            before = store.get(d)
            with pytest.raises(ValueError):
                store.update(d, title="changed", depends_on=bad, result="invalid")
            assert before == store.get(d)
    with AssignmentStore(actor) as store:
        with pytest.raises(ValueError, match="cycle"):
            store.update(child, depends_on=[e])
        with pytest.raises(ValueError):
            store.open(title="invalid", tracker_ref="bad", depends_on=["absent"])
        assert not any(row["tracker_ref"] == "bad" for row in store.list())
        assert "error" in call(actor, action="spawn", depends_on=[a], goal="D")
        assert "error" in call(actor, action="send", depends_on=[])
        assert "error" in call(actor, action="assignment", op="close", assignment_id=d, depends_on=[])
        assert "error" in call(actor, action="spawn", tasks=[{"goal": "D"}, {"goal": "D2"}], assignment_id=d)
        assert "error" in spawn(actor, d, "D", ephemeral=True)
        for op in ("update", "close"):
            with pytest.raises(ValueError):
                getattr(store, op)(d, result="premature")
        assert store.get(d)["status"] == "active"


def test_concurrent_cycle(actor):
    a, b = plan(actor, "A"), plan(actor, "B")

    def link(x, y):
        return call(actor, action="assignment", op="update", assignment_id=x, depends_on=[y])

    results = parallel(lambda: link(a, b), lambda: link(b, a))
    assert sum("error" in r for r in results) == 1
    with _transaction() as conn:
        assert conn.execute("SELECT COUNT(*) FROM assignment_dependencies").fetchone()[0] == 1


def test_pause_cancel_notification_and_finish(actor):
    from hermes_runtime.adapters.assignments_turn import (
        record_wake_assignments,
        review_open_assignments,
    )

    a, parent = plan(actor, "A"), plan(actor, "Parent")
    d = plan(actor, "D", parent_assignment_id=parent, depends_on=[a])
    with AssignmentStore(actor) as store, ProjectStore(actor) as projects, MailStore(actor) as mail:
        with _transaction() as conn:
            assert finish_state(conn, assignment(conn, d)) == "work"
            conn.execute("UPDATE assignments SET idle_count=2 WHERE assignment_id=?", (d,))
        entry = queue(actor, d, "D")
        p = projects.get(entry["subagent_id"])
        actor._touched_assignment_ids = {d, parent}
        assert not review_open_assignments(actor)
        assert "waiting" in record_wake_assignments(
            actor, "wake", {"persist_user_display_metadata": {"assignment_id": d}}
        )
        assert not projects.claim(p)
        with pytest.raises(ValueError):
            store.close(parent, result="premature")
        store.pause(d)
        (replay,) = spawn(actor, d, "D")["projects"]
        assert replay["message_id"] == entry["message_id"] and replay["pending_reason"] == "assignment_paused"
        store.pause(parent)
        store.close(a, outcome="cancelled")
        store.close(a, outcome="cancelled")
        assert not projects.claim(p)
        (row,) = mail.pending()
        assert a in row["content"] and d in row["content"] and "cancelled" in row["content"]
        assert row["event_key"] == f"dependency-unavailable:{d}:{a}"
        store.resume(parent)
        assert store.get(d)["dependency_state"] == "unavailable"
        assert store.get(d)["idle_count"] == 2
        store.update(d, depends_on=[])
        assert not mail.pending() and not projects.claim(p)
        assert not wakes(actor._session_db, entry["message_id"])
        store.resume(d)
        assert len(wakes(actor._session_db, entry["message_id"])) == 1
        assert json.loads(projects.claim(p)["dependency_start_json"]) == {"inputs": []}


def test_subtree_close_and_unprepared_unavailable(actor):
    with AssignmentStore(actor) as store, MailStore(actor) as mail:
        root = plan(actor, "Root")
        a = plan(actor, "A", parent_assignment_id=root)
        d = plan(actor, "D", depends_on=[a], parent_assignment_id=root)
        entry = queue(actor, d, "D")
        store.close(root, outcome="cancelled")
        assert not mail.pending()
        assert not wakes(actor._session_db, entry["message_id"])
        with ProjectStore(actor) as projects:
            assert projects.message(entry["message_id"])["state"] == "cancelled"
        b = plan(actor, "B")
        e = plan(actor, "E", depends_on=[b])
        store.close(b)
        (row,) = mail.pending()
        assert "closed without result" in row["content"] and e in row["content"]
        with pytest.raises(ValueError):
            store.open(title="Invalid", depends_on=[b])
        store.close(e, outcome="cancelled")
        assert not mail.pending()


def test_source_rework_human_and_stale_wake(actor):
    a = plan(actor, "A", revision="H1")
    d = plan(actor, "D", depends_on=[a])
    entry = queue(actor, d, "D")
    _, worker, message = _claim_child(actor, a, "A")
    h1 = _settle_report(actor, worker, message, "obsolete")
    with AssignmentStore(actor) as store, ProjectStore(actor) as projects:
        p = projects.get(entry["subagent_id"])
        accept(actor, a, h1)
        accept(actor, a, h1)
        store.pause(a)
        assert not projects.claim(p)
        store.resume(a)
        store.update(a, revision="H2")
        assert not projects.claim(p)
        returned = _send_claim(actor, worker, a, "correct", h1)
        store.update(a, revision="H1")
        assert not projects.claim(p)
        store.update(a, revision="H2")
        h2 = _settle_report(actor, worker, returned, "corrected")
        with pytest.raises(ValueError):
            store.update(a, accept_report_id=h1, reason="private reason")
        store.update(a, requires_human=True)
        with pytest.raises(ValueError):
            store.close(a, accept_report_id=h2, reason="ok")
        assert store.get(a)["accepted_id"] == h1
        accept(actor, a, h2)
        assert not projects.claim(p)
        actor._assignment_human = True
        store.update(a, human_approved=True, revision="H2")
        start = projects.claim(p)
        snapshot = start["dependency_start_json"]
        assert h2 in snapshot and "obsolete" not in snapshot
        _send_claim(actor, worker, a, "again", h2)
        projects.release(start)
        assert projects.claim(p)["dependency_start_json"] == snapshot


def test_replacement_and_acl(actor):
    a = plan(actor, "A")
    d = plan(actor, "D", depends_on=[a])
    old = queue(actor, d, "D")
    new = queue(actor, d, "D2", replace_generation=1)
    assert new["generation"] == 2
    with ProjectStore(actor) as projects, AssignmentStore(actor) as store:
        assert projects.message(old["message_id"])["state"] == "cancelled"
        assert not projects.claim(projects.get(old["subagent_id"]))
        owner_id = plan(actor, "Owner")
        owner, _, _ = _claim_child(actor, owner_id, "owner")
        child = plan(owner, "child")
        for bad in [child, "asgn-" + "0" * 32]:
            assert (
                call(actor, action="assignment", op="update", assignment_id=d, depends_on=[bad])["error"]
                == "Unavailable assignment dependency"
            )
        assert "error" in call(owner, action="assignment", op="update", assignment_id=owner_id, depends_on=[])
        assert "error" in call(owner, action="assignment", op="update", assignment_id=child, depends_on=[a])
        owner._delegate_role = "leaf"
        assert "error" in call(owner, action="assignment", op="update", assignment_id=child, depends_on=[])
        owner._delegate_role = "orchestrator"
        _claim_child(actor, owner_id, "replacement", replace_generation=1)
        assert "error" in call(owner, action="assignment", op="update", assignment_id=child, depends_on=[])
        store.close(a, result="approved")
        assert projects.claim(projects.get(new["subagent_id"]))["message_id"] == new["message_id"]


def test_attach_existing_and_no_route(actor):
    a, d = plan(actor, "A"), plan(actor, "D")
    with ProjectStore(actor) as projects, AssignmentStore(actor) as store:
        project = projects.create("D", "D", None)
        projects.assign = True
        mid = projects.enqueue(project, "D", ROUTE, assignment_id=d)
        store.update(d, depends_on=[a], revision="H2")
        assert not projects.claim(project)
        assert store.get(d)["dependency_message_id"] == mid
        assert projects.message(mid)["revision"] == "H2"
        store.update(d, depends_on=[])
        assert projects.claim(project)["message_id"] == mid
        e = plan(actor, "E", depends_on=[a])
        with pytest.raises(ValueError, match="route"):
            _enqueue_spawn(actor, projects, [{"project": "E", "goal": "E"}], {"wake": True}, e)
        assert not store.get(e)["executor_id"]


def test_nested_mail_moves_to_new_issuer(actor):
    root = plan(actor, "Root")
    old, _, _ = _claim_child(actor, root, "orchestrator")
    a = plan(old, "A")
    d = plan(old, "D", depends_on=[a])
    with AssignmentStore(old) as store, MailStore(old) as mail:
        store.close(a, outcome="cancelled")
        (notice,) = mail.pending()
        assert json.loads(notice["origin_json"])["assignment_id"] == root
        new, _, _ = _claim_child(actor, root, "next", replace_generation=1)
        assert not mail.pending()
        with MailStore(new) as inbox:
            (moved,) = inbox.pending()
            assert moved["message_id"] == notice["message_id"] and d in moved["content"]


def gateway(actor, tasks):
    from gateway.config import Platform

    return SimpleNamespace(
        _session_db=actor._session_db,
        _retain_background_task=tasks.append,
        _build_process_event_source=lambda event: SimpleNamespace(platform=Platform.TELEGRAM),
        _resolve_session_agent_runtime=lambda **kw: (
            actor.model,
            dict(provider=actor.provider, api_mode=actor.api_mode, api_key=actor.api_key, base_url=actor.base_url),
        ),
        _resolve_turn_toolsets=lambda *args: (["delegation"], []),
    )


async def deliver(actor, event):
    import asyncio

    from hermes_runtime.adapters.project_mail import (
        dispatch_project_mail,
        is_project_mail,
    )

    assert is_project_mail(event)
    tasks = []
    runner = gateway(actor, tasks)
    result = await dispatch_project_mail(runner, event, HOME_SESSION_ID)
    await asyncio.gather(*tasks)
    return result


def test_parallel_dispatch_gateway_and_native_inputs(actor, monkeypatch):
    import asyncio

    from tests.tools.test_delegate_mail_live import _response
    from tests.waiting import wait_until
    from tools.async_delegation import (
        claim_completion_delivery,
        defer_completion_delivery,
        has_live_for_session,
    )

    db = actor._session_db
    seen = []
    barrier = Barrier(3)
    ids = {key: plan(actor, key, revision="H1") for key in "ABC"}
    d = plan(actor, "D", depends_on=list(ids.values()))
    e = plan(actor, "E", depends_on=[d])
    first, last = queue(actor, d, "D"), queue(actor, e, "E")

    def model(self, payload, *args, **kwargs):
        seen.append((self._assignment_id, json.dumps(payload["messages"])))
        if self._assignment_id in ids.values():
            barrier.wait(timeout=30)
        return _response("approved-" + self._assignment_id)

    monkeypatch.setattr(AIAgent, "_interruptible_api_call", model)
    monkeypatch.setattr(AIAgent, "_interruptible_streaming_api_call", model)
    with ProjectStore(actor) as projects:
        receipts = [spawn(actor, aid, key) for key, aid in ids.items()]
        # settle marks the project input completed before runner's final recover_projects.
        # Let all three recoveries finish before acceptance makes D claimable.
        wait_until(lambda: not has_live_for_session(parent_session_id=HOME_SESSION_ID), timeout=40)
        for response in receipts:
            mid = response["projects"][0]["message_id"]
            receipt = projects.message(mid)
            assert receipt["state"] == "completed" and receipt["published"] == 1, response
            with _transaction() as conn:
                conn.execute(
                    "UPDATE delegated_project_messages SET result_json=json_set(result_json,'$.tool_trace','TRACE_MARKER') "
                    "WHERE message_id=?",
                    (mid,),
                )
            accept(actor, response["projects"][0]["assignment_id"], mid)
        assert len(seen) == 3
        for aid, entry in [(d, first), (e, last)]:
            mid = entry["message_id"]
            (event,) = wakes(db, mid)
            assert claim_completion_delivery(event["delegation_id"], "consumer")
            assert not claim_completion_delivery(event["delegation_id"], "other")
            assert asyncio.run(deliver(actor, event)) is False
            assert defer_completion_delivery(event["delegation_id"], "consumer")
            wait_until(lambda: not has_live_for_session(parent_session_id=HOME_SESSION_ID), timeout=20)
            receipt = projects.message(mid)
            assert receipt["state"] == "completed" and receipt["published"] == 1
            assert asyncio.run(deliver(actor, event)) is True
            assert (
                db._read_one("SELECT COUNT(*) FROM messages WHERE role='user' AND platform_message_id=?", (mid,))[
                    0
                ]
                == 1
            )
            (text,) = [text for current, text in seen if current == aid]
            assert "dependency_results" in text and "private reason" not in text and "TRACE_MARKER" not in text
            for source in ids.values():
                assert ("approved-" + source in text) == (aid == d)
            if aid == d:
                assert not wakes(db, last["message_id"])
                accept(actor, d, mid)
            else:
                assert "approved-" + d in text
        assert len(seen) == 5


def test_recovery_and_gateway_share_one_dependency_claim(actor, monkeypatch):
    import asyncio
    from threading import Event

    from tests.tools.test_delegate_mail_live import _response
    from tests.waiting import wait_until
    from tools.async_delegation import (
        claim_completion_delivery,
        complete_completion_delivery,
        defer_completion_delivery,
        get_durable_delegation,
        has_live_for_session,
    )
    from tools.delegate_projects import recover_projects

    db = actor._session_db
    source = plan(actor, "source")
    d = plan(actor, "D", depends_on=[source])
    entry = queue(actor, d, "D")
    mid = entry["message_id"]
    entered, release = Event(), Event()
    calls = []

    def model(self, payload, *args, **kwargs):
        calls.append(self._delegation_id)
        entered.set()
        assert release.wait(30)
        return _response("one report")

    monkeypatch.setattr(AIAgent, "_interruptible_api_call", model)
    monkeypatch.setattr(AIAgent, "_interruptible_streaming_api_call", model)
    change(actor, "close", assignment_id=source, result="approved")
    (event,) = wakes(db, mid)
    wake = event["delegation_id"]
    assert claim_completion_delivery(wake, "gateway")
    with ProjectStore(actor) as projects:
        try:
            # Race direct recovery against the gateway, keeping D live for a stale delivery.
            _, handled = parallel(lambda: recover_projects(actor), lambda: asyncio.run(deliver(actor, event)))
            if handled is False:
                assert defer_completion_delivery(wake, "gateway")
                assert claim_completion_delivery(wake, "gateway")
            else:
                assert handled is True
            assert entered.wait(20)
            running = projects.message(mid)
            assert running["state"] == "running" and running["claim_token"]
            assert json.loads(running["dependency_start_json"])["inputs"] == [
                {"assignment_id": source, "revision": "", "result": "approved"}
            ]
            assert asyncio.run(deliver(actor, event)) is True
            assert complete_completion_delivery(wake, "gateway")
            assert projects.message(mid)["claim_token"] == running["claim_token"]
        finally:
            release.set()
        wait_until(lambda: not has_live_for_session(parent_session_id=HOME_SESSION_ID), timeout=20)
        recover_projects(actor)
        assert asyncio.run(deliver(actor, event)) is True
        final = projects.message(mid)
        assert final["state"] == "completed" and final["published"] == 1
        assert final["dependency_start_json"] == running["dependency_start_json"]
        assert get_durable_delegation(mid)["result"]["summary"] == "one report"
        assert calls == [mid]
        assert [
            row[0]
            for row in db._read_all(
                "SELECT message_id FROM delegated_project_messages WHERE assignment_id=?", (d,)
            )
        ] == [mid]
        assert (
            db._read_one("SELECT COUNT(*) FROM messages WHERE role='user' AND platform_message_id=?", (mid,))[0]
            == 1
        )


@pytest.mark.parametrize("initializer", ["session", "raw"])
def test_upgrade_old_pending(tmp_path, initializer):
    import sqlite3

    from hermes_state import SessionDB
    from tools.async_delegation import _initialize_schema

    path = tmp_path / "old.db"
    with SessionDB(db_path=path):
        pass
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            DROP INDEX idx_assignment_start;
            DROP TABLE assignment_dependencies;
            ALTER TABLE delegated_project_messages DROP COLUMN dependency_start_json;
            INSERT INTO delegated_projects(subagent_id,parent_session_id,project_key,session_id,goal,created_at,updated_at)
                VALUES ('worker','main','legacy','worker','old goal',1,1);
            INSERT INTO delegated_project_messages(message_id,subagent_id,content,origin_json,accepted_at)
                VALUES ('old','worker','old content','{}',1);
        """)
    if initializer == "raw":
        with sqlite3.connect(path) as conn:
            _initialize_schema(conn)
    with SessionDB(db_path=path) as db:
        assert tuple(
            db._read_one("SELECT content,state,dependency_start_json FROM delegated_project_messages")
        ) == ("old content", "pending", None)
        assert not db._read_all("SELECT * FROM assignment_dependencies")
    with sqlite3.connect(path) as conn:
        _initialize_schema(conn)
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='idx_assignment_start'").fetchone()


@pytest.mark.parametrize(
    "boundary", ["sync_revision", "publish", "wake", "delivered", "claim", "user", "answer", "settled"]
)
def test_process_exit(actor, boundary, monkeypatch):
    import asyncio
    import os
    import subprocess
    import sys
    from pathlib import Path
    from queue import Queue

    from hermes_constants import get_hermes_home
    from tests.tools.test_delegate_mail_live import _response
    from tests.waiting import wait_until
    from tools.async_delegation import (
        restore_undelivered_completions,
        sweep_orphaned_completions,
    )

    db = actor._session_db
    a = plan(actor, "A")
    d = plan(actor, "D", depends_on=[a])
    entry = queue(actor, d, "D")
    mid = entry["message_id"]
    script = """
import os, sys, json
from types import SimpleNamespace
from pathlib import Path
from hermes_runtime.standalone.config import activate_home
from hermes_state import SessionDB
from tools import assignment_dependencies as deps
from tools.assignments import AssignmentStore
from tools.delegate_project_store import ProjectStore
from tools.async_delegation import claim_completion_delivery, complete_completion_delivery

boundary, a, pid = sys.argv[1:]
home = Path(os.environ["HERMES_HOME"])
activate_home(home)
db = SessionDB()
actor = SimpleNamespace(session_id="agentready_home", _session_db=db, platform="gateway")
def crash(frame, event, arg):
    if event == "call" and frame.f_code is getattr(deps, boundary).__code__:
        os._exit(73)
if boundary in ("sync_revision", "publish"):
    sys.setprofile(crash)
with AssignmentStore(actor) as store:
    store.close(a, result="public-source")
if boundary == "wake":
    os._exit(73)
if boundary == "delivered":
    wake = db._read_one("SELECT delegation_id FROM async_delegations WHERE delegation_id LIKE 'project-recovery-%'")[0]
    assert claim_completion_delivery(wake, "first")
    assert complete_completion_delivery(wake, "first")
    os._exit(73)
with ProjectStore(actor) as store:
    p = store.get(pid)
    m = store.claim(p)
    assert m and "public-source" in m["dependency_start_json"]
    if boundary == "claim":
        os._exit(73)
    db.create_session(pid, source="delegate", parent_session_id=actor.session_id,
                      model_config={"_delegate_from":actor.session_id})
    db.append_message(pid,"user","[Assignment] public-source",platform_message_id=m["message_id"])
    if boundary == "user":
        os._exit(73)
    db.append_message(pid,"assistant","saved answer",finish_reason="stop")
    if boundary == "answer":
        os._exit(73)
    assert boundary == "settled"
    assert store.settle(p,m,{"status":"completed","summary":"saved answer"})
    os._exit(73)
"""
    proc = subprocess.run(
        [sys.executable, "-c", script, boundary, a, entry["subagent_id"]],
        env={**os.environ, "HERMES_HOME": str(get_hermes_home())},
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        timeout=40,
        check=False,
    )
    assert proc.returncode == 73, proc.stdout + proc.stderr
    inbox = Queue()
    if boundary == "sync_revision":
        assert not restore_undelivered_completions(inbox)
        assert not wakes(db, mid)
        with AssignmentStore(actor) as store:
            assert store.get(a)["status"] == "active"
        return
    replay = (
        sweep_orphaned_completions
        if boundary in ("delivered", "claim", "user")
        else restore_undelivered_completions
    )
    assert replay(inbox)
    event = inbox.get_nowait()
    assert event["mail_project_message_id"] == mid
    if boundary == "delivered":
        assert len(wakes(db, mid)) == 1
    seen = []

    def model(self, payload, *args, **kwargs):
        seen.append(json.dumps(payload["messages"]))
        return _response("resumed answer")

    monkeypatch.setattr(AIAgent, "_interruptible_api_call", model)
    monkeypatch.setattr(AIAgent, "_interruptible_streaming_api_call", model)
    asyncio.run(deliver(actor, event))
    with ProjectStore(actor) as store:
        wait_until(lambda: store.message(mid)["published"] == 1, timeout=20)
        assert store.message(mid)["state"] == "completed"
        assert "public-source" in store.message(mid)["dependency_start_json"]
    assert len(seen) == (0 if boundary in ("answer", "settled") else 1)
    if seen:
        assert "public-source" in seen[0]
    assert (
        db._read_one("SELECT COUNT(*) FROM messages WHERE role='user' AND platform_message_id=?", (mid,))[0] == 1
    )
    assert db._read_one("SELECT COUNT(*) FROM async_delegations WHERE delegation_id=?", (mid,))[0] == 1


def test_nested_pending_and_detached_result(actor, monkeypatch):
    import asyncio

    from tests.tools.test_delegate_mail_live import _response

    root = plan(actor, "Root")
    with ProjectStore(actor) as projects:
        (entry,) = _enqueue_spawn(actor, projects, [{"project": "owner", "goal": "Coordinate"}], ROUTE, root)
        project = projects.get(entry["subagent_id"])
        claim = projects.claim(project)
        owner = _actor(
            actor._session_db,
            project["session_id"],
            platform="subagent",
            side_agent=True,
            _delegate_depth=1,
            _delegate_role="orchestrator",
            _assignment_id=root,
            _persistent_project_id=project["subagent_id"],
            _assignment_claim=claim["claim_token"],
            _delegation_id=entry["message_id"],
            model=actor.model,
            provider=actor.provider,
            api_mode=actor.api_mode,
            api_key=actor.api_key,
            base_url=actor.base_url,
        )
        a = plan(owner, "A")
        d = plan(owner, "D", depends_on=[a])
        queued = queue(owner, d, "D")
        change(owner, "close", assignment_id=a, result="nested source")
        assert projects.settle(project, claim, {"status": "completed", "summary": "waiting"})
        with AssignmentStore(actor) as store:
            assert not store.get(root)["report_id"]
        (event,) = wakes(actor._session_db, queued["message_id"])
        assert event["project_mail_root"] == HOME_SESSION_ID

    seen = []

    def model(self, payload, *args, **kwargs):
        seen.append((self._delegate_depth, json.dumps(payload["messages"])))
        return _response("detached answer")

    monkeypatch.setattr(AIAgent, "_interruptible_api_call", model)
    monkeypatch.setattr(AIAgent, "_interruptible_streaming_api_call", model)
    assert asyncio.run(deliver(actor, event)) is False
    assert len(seen) == 1 and seen[0][0] == 2 and "nested source" in seen[0][1]
    with MailStore(owner) as inbox, MailStore(actor) as main:
        (row,) = inbox.pending()
        assert row["event_key"] == "result:" + queued["message_id"]
        assert not main.pending()


def test_stale_wake_and_same_process_republish(actor):
    import asyncio
    from queue import Queue

    from tools.async_delegation import (
        claim_completion_delivery,
        complete_completion_delivery,
        sweep_orphaned_completions,
    )

    a = plan(actor, "A")
    d = plan(actor, "D", depends_on=[a])
    entry = queue(actor, d, "D")
    with AssignmentStore(actor) as store, ProjectStore(actor) as projects:
        p = projects.get(entry["subagent_id"])
        store.close(a, result="A")
        (event,) = wakes(actor._session_db, entry["message_id"])
        identity = event["delegation_id"]
        assert claim_completion_delivery(identity, "stale")
        assert complete_completion_delivery(identity, "stale")
        q = Queue()
        assert sweep_orphaned_completions(q) == 1
        assert q.get_nowait()["delegation_id"] == identity
        b = plan(actor, "B")
        store.update(d, depends_on=[b])
        assert asyncio.run(deliver(actor, event)) is False
        assert not projects.claim(p)
        projects.pause(p["subagent_id"])
        store.close(b, result="B")
        assert not projects.claim(p)
        projects.pause(p["subagent_id"], False)
        assert not publish_recovery_wakeups()
        claim = projects.claim(p)
        assert claim["message_id"] == entry["message_id"]
        assert b in claim["dependency_start_json"] and a not in claim["dependency_start_json"]


def test_lost_scope_and_compression(actor):
    from hermes_runtime.adapters.state import ensure_home_head

    db = actor._session_db
    group = plan(actor, "Group")
    a = plan(actor, "A", parent_assignment_id=group)
    d = plan(actor, "D", depends_on=[a])
    entry = queue(actor, d, "D")
    db.end_session(HOME_SESSION_ID, "compression")
    db.create_session("tip", source="agentready", parent_session_id=HOME_SESSION_ID)
    ensure_home_head()
    actor.session_id = "tip"
    with AssignmentStore(actor) as store, ProjectStore(actor) as projects:
        store.update(d, depends_on=[a])
        _claim_child(actor, group, "new owner")
        view = store.get(d)
        assert view["dependency_state"] == "unavailable"
        assert a not in json.dumps(view)
        p = projects.get(entry["subagent_id"])
        assert not projects.claim(p)
        store.update(d, depends_on=[])
        assert projects.claim(p)["message_id"] == entry["message_id"]


def test_update_claim_race(actor):
    a, b = plan(actor, "A"), plan(actor, "B")
    d = plan(actor, "D", depends_on=[a])
    entry = queue(actor, d, "D")
    with AssignmentStore(actor) as store, ProjectStore(actor) as projects:
        p = projects.get(entry["subagent_id"])
        store.close(a, result="A")
        result, claim = parallel(
            lambda: call(actor, action="assignment", op="update", assignment_id=d, depends_on=[b]),
            lambda: projects.claim(p),
        )
        if claim:
            assert "error" in result and a in claim["dependency_start_json"]
        else:
            assert result["success"] and not projects.claim(p)
            store.close(b, result="B")
            assert b in projects.claim(p)["dependency_start_json"]


def test_shared_ready_source_and_send(actor):
    a = plan(actor, "A")
    first = plan(actor, "first", depends_on=[a])
    second = plan(actor, "second", depends_on=[a])
    with ProjectStore(actor) as projects, AssignmentStore(actor) as store:
        p = projects.create("first", "first", None)
        args = dict(
            action="send",
            message="investigate",
            event_id="start",
            assignment_id=first,
            subagent_id=p["subagent_id"],
        )
        (entry,) = call(actor, **args)["projects"]
        assert entry["pending_reason"] == "assignment_dependencies"
        assert call(actor, **args)["projects"] == [entry]
        assert "error" in call(actor, **dict(args, message="different"))
        assert "error" in call(actor, **dict(args, event_id="second"))
        store.close(a, result="one")
        (q,) = _enqueue_spawn(actor, projects, [{"project": "second", "goal": "second"}], ROUTE, second)
        for project in [p, projects.get(q["subagent_id"])]:
            claim = projects.claim(project)
            assert json.loads(claim["dependency_start_json"]) == {
                "inputs": [{"assignment_id": a, "revision": "", "result": "one"}]
            }


def test_concurrent_reports_replay_and_visibility(actor):
    from agent.inline_tool_executors import _session_search
    from tools.delegate_projects import project_action

    a, b = plan(actor, "A"), plan(actor, "B")
    d = plan(actor, "D", depends_on=[a, b])
    left, right = parallel(lambda: spawn(actor, d, "D"), lambda: spawn(actor, d, "D"))
    assert left["projects"] == right["projects"]
    (entry,) = left["projects"]
    _, pa, ma = _claim_child(actor, a, "A")
    _, pb, mb = _claim_child(actor, b, "B")
    first = _settle_report(actor, pa, ma)
    last = _settle_report(actor, pb, mb)
    project_action(actor, "read", subagent_id=pa["subagent_id"])
    project_action(actor, "list")
    assert not wakes(actor._session_db, entry["message_id"])
    parallel(lambda: accept(actor, a, first), lambda: accept(actor, b, last))
    assert len(wakes(actor._session_db, entry["message_id"])) == 1
    with ProjectStore(actor) as projects:
        project = projects.get(entry["subagent_id"])
        claim = projects.claim(project)
        child = _actor(
            actor._session_db,
            project["session_id"],
            platform="subagent",
            _delegate_depth=1,
            _assignment_claim=claim["claim_token"],
            _persistent_project_id=project["subagent_id"],
            _assignment_id=d,
            _delegation_id=entry["message_id"],
        )
        with AssignmentStore(child) as store:
            assert a not in json.dumps(store.list())
        assert "error" in json.loads(_session_search(child, {"session_id": pa["session_id"]}, None))
        with pytest.raises(ValueError):
            project_action(child, "read", subagent_id=pa["subagent_id"])


def test_mail_archive_and_stale_cancel(actor):
    import asyncio
    from tools.delegate_mail import mail_action
    from tools.delegate_mail_work import ensure_mail_input

    a = plan(actor, "A")
    d = plan(actor, "D", depends_on=[a])
    entry = queue(actor, d, "D")
    with AssignmentStore(actor) as store, ProjectStore(actor) as projects:
        p = projects.get(entry["subagent_id"])
        mail_action(actor, "message", p["subagent_id"], "ordinary mail", "note")
        assert not ensure_mail_input(actor, projects, p)
        assert not projects.claim(p)
        store.close(a, result="finished")
        (event,) = wakes(actor._session_db, entry["message_id"])
        projects.pause(p["subagent_id"], archive=True)
        assert not projects.claim(p)
        with _transaction() as conn:
            assert finish_state(conn, assignment(conn, d)) == "work"
        store.close(d, outcome="cancelled")
        assert asyncio.run(deliver(actor, event)) is True
        assert projects.message(entry["message_id"])["state"] == "cancelled"


def test_invalid_profile_and_foreign_lineage(actor, tmp_path):
    from hermes_state import SessionDB

    a = plan(actor, "A")
    d = plan(actor, "D", depends_on=[a])
    with SessionDB(db_path=tmp_path / "other.db") as db:
        other = _actor(db)
        assert "error" in call(other, action="assignment", op="update", assignment_id=d, depends_on=[])
    with AssignmentStore(_actor(actor._session_db, sid="different")) as store:
        foreign = store.open(title="foreign private")["assignment_id"]
    result = call(actor, action="assignment", op="update", assignment_id=d, depends_on=[foreign])
    assert result["error"] == "Unavailable assignment dependency"
    assert "error" in call(
        actor, action="assignment", op="update", assignment_id=d, depends_on=[], metadata={"assignment_id": a}
    )
    with AssignmentStore(actor) as store:
        assert store.get(d)["depends_on"] == [a]


def test_transport_capacity_releases_same_snapshot(actor, monkeypatch):
    import asyncio
    from threading import Event

    from tests.tools.test_delegate_mail_live import _response
    from tests.waiting import wait_until
    from tools.async_delegation import dispatch_async_delegation
    from tools.delegate_tool import _get_max_concurrent_children

    a = plan(actor, "A")
    d = plan(actor, "D", depends_on=[a])
    entry = queue(actor, d, "D")
    mid = entry["message_id"]
    change(actor, "close", assignment_id=a, result="input")
    (event,) = wakes(actor._session_db, mid)
    release = Event()
    seen = []

    def occupy():
        assert release.wait(30)
        return {"status": "completed", "summary": "done"}

    def model(self, payload, *args, **kwargs):
        seen.append(self._delegation_id)
        return _response("done")

    monkeypatch.setattr(AIAgent, "_interruptible_api_call", model)
    monkeypatch.setattr(AIAgent, "_interruptible_streaming_api_call", model)
    with ProjectStore(actor) as projects:
        capacity = _get_max_concurrent_children()
        try:
            handles = [
                dispatch_async_delegation(
                    goal="busy",
                    context=None,
                    toolsets=None,
                    role="leaf",
                    model=actor.model,
                    session_key="home",
                    parent_session_id=HOME_SESSION_ID,
                    runner=occupy,
                    max_async_children=capacity,
                )
                for _ in range(capacity)
            ]
            assert all(h["status"] == "dispatched" for h in handles)
            assert asyncio.run(deliver(actor, event)) is False
            row = projects.message(mid)
            assert not seen and row["state"] == "pending" and row["claim_token"] is None
            assert json.loads(row["dependency_start_json"])["inputs"][0]["result"] == "input"
        finally:
            release.set()
        for handle in handles:
            wait_until(
                lambda: actor._session_db._read_one(
                    "SELECT 1 FROM async_delegations WHERE delegation_id=? AND state='completed'",
                    (handle["delegation_id"],),
                )
            )
        assert asyncio.run(deliver(actor, event)) is False
        wait_until(lambda: projects.message(mid)["published"] == 1, timeout=20)
        assert seen == [mid]
        assert projects.message(mid)["dependency_start_json"] == row["dependency_start_json"]


def test_send_cannot_reuse_another_receipt(actor):
    source = plan(actor, "source")
    d = plan(actor, "D", depends_on=[source])
    with ProjectStore(actor) as projects, AssignmentStore(actor) as assignments:
        p = projects.create("existing", "original", None)
        mid = projects.enqueue(p, "original", ROUTE, "same")
        ordinary = projects.claim(p)
        assert ordinary["message_id"] == mid
        assert projects.settle(p, ordinary, {"status": "completed", "summary": "done"})
        response = call(
            actor,
            action="send",
            message="review",
            subagent_id=p["subagent_id"],
            assignment_id=d,
            event_id="same",
        )
        assert "error" in response
        assert not assignments.get(d)["dependency_message_id"]


@pytest.mark.parametrize("intermediate", [False, True])
def test_prepared_input_follows_newly_assigned_parent(actor, intermediate):
    root = plan(actor, "Group")
    parent = plan(actor, "Section", parent_assignment_id=root) if intermediate else root
    a = plan(actor, "A", parent_assignment_id=parent)
    d = plan(actor, "D", parent_assignment_id=parent, depends_on=[a])
    entry = queue(actor, d, "D")
    if intermediate:
        change(actor, "close", assignment_id=a, result="OK")
        with ProjectStore(actor) as projects:
            original = projects.claim(projects.get(entry["subagent_id"]))
            projects.release(original)
    owner, _, _ = _claim_child(actor, root, "new-owner")
    if not intermediate:
        change(owner, "close", assignment_id=a, result="OK")
    with ProjectStore(owner) as projects:
        worker = projects.get(entry["subagent_id"])
        claim = projects.claim(worker)
        assert claim["message_id"] == entry["message_id"]
        _settle_report(owner, worker, claim, "comparison")
    with MailStore(owner) as inbox, MailStore(actor) as main:
        (row,) = inbox.pending()
        assert row["event_key"] == "result:" + entry["message_id"]
        assert json.loads(row["origin_json"])["assignment_id"] == root
        assert not main.pending()


def test_hold_survives_replay(actor):
    a = plan(actor, "source")
    d = plan(actor, "D", depends_on=[a])
    entry = queue(actor, d, "D")
    change(
        actor,
        "update",
        assignment_id=d,
        status="blocked",
        blocker="approval",
        unblock="confirm",
    )
    (replay,) = spawn(actor, d, "D")["projects"]
    assert replay["message_id"] == entry["message_id"]
    with AssignmentStore(actor) as store, ProjectStore(actor) as projects:
        store.close(a, result="OK")
        assert store.get(d)["status"] == "blocked"
        assert not projects.claim(projects.get(entry["subagent_id"]))


def test_unavailable_notice_follows_paused_recipient(actor):
    root = plan(actor, "Group")
    owner, _, _ = _claim_child(actor, root, "owner")
    a = plan(owner, "A")
    d = plan(owner, "D", depends_on=[a])
    change(owner, "close", assignment_id=a, outcome="cancelled")
    with AssignmentStore(actor) as store, MailStore(owner) as inbox:
        (notice,) = inbox.pending()
        store.pause(root)
        assert not inbox.pending()
        store.resume(root)
        (after,) = inbox.pending()
        assert notice["message_id"] == after["message_id"] and d in after["content"]


@pytest.mark.asyncio
async def test_gateway_defer_has_only_one_retry_owner(actor, main_home, monkeypatch):
    import asyncio
    from queue import Queue

    from hermes_runtime.adapters.state import main_gateway_origin
    from tests.hermes_runtime.test_main_cron_wake import owner
    from tests.waiting import async_wait_until
    from tools.async_delegation import sweep_orphaned_completions
    from tools.process_registry import process_registry

    home, db = main_home
    runner, _ = await owner(home, db, monkeypatch, "dependency-gateway")
    inbox = Queue()
    monkeypatch.setattr(process_registry, "completion_queue", inbox)
    a = plan(actor, "source")
    d = plan(actor, "D", depends_on=[a])
    route = dict(main_gateway_origin(session_store=runner.session_store), wake=True)
    with ProjectStore(actor) as projects, AssignmentStore(actor) as store:
        (entry,) = _enqueue_spawn(actor, projects, [{"project": "D", "goal": "report"}], route, d)
        store.close(a, result="OK")
        store.pause(d)
        (evt,) = wakes(db, entry["message_id"])
        assert inbox.qsize() == 1

        def delivery():
            return tuple(
                db._read_one(
                    "SELECT delivery_state, delivery_claim, delivery_attempts, updated_at FROM async_delegations "
                    "WHERE delegation_id=?",
                    (evt["delegation_id"],),
                )
            )

        before = delivery()
        runner._running = True
        watcher = asyncio.create_task(runner._async_delegation_watcher(interval=60))
        try:
            await async_wait_until(lambda: delivery() != before and delivery()[1] is None, timeout=45)
        finally:
            runner._running = False
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
            runner.session_store.close_all_db_handles()
        assert delivery()[:3] == ("pending", None, 0)
        assert not projects.claim(projects.get(entry["subagent_id"]))
        store.resume(d)
        sweep_orphaned_completions(inbox)
        assert inbox.qsize() == 1
        assert inbox.get_nowait()["delegation_id"] == evt["delegation_id"]


def test_timer_cannot_replace_prepared_start(actor, monkeypatch):
    from cron.jobs import create_job
    from hermes_runtime.standalone.events import admit_cron, main_schedule_origin
    from tools.delegate_mail_work import ensure_mail_input

    a = plan(actor, "source")
    d = plan(actor, "D", depends_on=[a])
    entry = queue(actor, d, "D")
    monkeypatch.setattr("hermes_runtime.adapters.state.main_gateway_origin", lambda: ROUTE)
    job = create_job("Check later", "every 5m", assignment_id=d, origin=main_schedule_origin())
    ok, _, mail_id, _ = admit_cron(job, execution_id="one")
    assert ok
    with ProjectStore(actor) as projects, AssignmentStore(actor) as store:
        p = projects.get(entry["subagent_id"])
        assert not ensure_mail_input(actor, projects, p, mail_id=mail_id)
        assert not projects.claim(p)
        store.close(a, result="ok")
        assert projects.claim(p)["message_id"] == entry["message_id"]


def test_retired_unclaimed_mail_does_not_supersede_accepted_report(actor):
    from tools.delegate_mail_work import ensure_mail_input

    a = plan(actor, "source")
    d = plan(actor, "D", depends_on=[a])
    entry = queue(actor, d, "D")
    _, worker, message = _claim_child(actor, a, "A")
    report = _settle_report(actor, worker, message)
    accept(actor, a, report)
    with (
        MailStore(actor) as mail,
        ProjectStore(actor) as projects,
        AssignmentStore(actor) as store,
    ):
        receipt = mail.send(worker["subagent_id"], "note", "note")
        wake = ensure_mail_input(actor, projects, worker, mail_id=receipt["message_id"])
        assert wake
        store.pause(a)
        assert projects.message(wake)["state"] == "cancelled"
        assert not projects.claim(projects.get(entry["subagent_id"]))
        store.resume(a)
        assert store.get(d)["dependency_reports"] == [report]
        assert projects.claim(projects.get(entry["subagent_id"]))["message_id"] == entry["message_id"]
