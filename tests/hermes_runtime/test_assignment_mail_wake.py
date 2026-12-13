"""AGE-45: mailbox receipts survive holds without blocking deployment."""

import json
from queue import Queue

import pytest

from tests.hermes_runtime.test_assignments import _actor, _inline_workers
from tools.assignments import AssignmentStore, dispatch
from tools.async_delegation import restore_undelivered_completions
from tools.delegate_mail import mail_action
from tools.delegate_mail_store import MailStore
from tools.delegate_project_store import ProjectStore, _transaction
from tools.delegate_projects import project_action, recover_project_work

pytest_plugins = ["tests.hermes_runtime.test_main_schedule_tools"]


@pytest.fixture
def worker(main_home, monkeypatch):
    _, db = main_home
    actor = _actor(db)
    _inline_workers(monkeypatch)
    with AssignmentStore(actor) as store:
        aid = store.open(title="Worker", goal="Handle mail")["assignment_id"]
    project = project_action(actor, "spawn", tasks=[{"goal": "Start", "project": "worker"}],
                             assignment_id=aid)["projects"][0]
    return actor, aid, project["subagent_id"]


def _live(actor, sub):
    return [tuple(row) for row in actor._session_db._read_all(
        "SELECT state,owner_pid,published FROM delegated_project_messages WHERE subagent_id=? "
        "AND state IN ('pending','running')", (sub,),
    )]


@pytest.mark.parametrize("status", ["blocked", "paused"])
def test_held_mail_without_owner(worker, status):
    actor, aid, sub = worker
    with AssignmentStore(actor) as store:
        store.update(aid, status=status)
    sent = mail_action(actor, "message", sub, "First", event_id="evt")
    mail_action(actor, "message", sub, "Second")
    for _ in range(2):
        recover_project_work(actor)
    assert _live(actor, sub) == []
    assert sent["pending_reason"] == "assignment_" + status
    with AssignmentStore(actor) as store:
        assert store.get(aid)["status"] == status
    assert actor._session_db._read_one(
        "SELECT content FROM delegation_mail WHERE message_id=? AND delivered_at IS NULL", (sent["message_id"],)
    )[0] == "First"


def _record_delivery(actor, monkeypatch):
    """Replace only the child model boundary. Stage mail and acknowledge real native history."""
    from tools.delegate_mail_work import stage_mail_input

    delivered = []
    db = actor._session_db

    def build(parent, store, project, message):
        sid = project["session_id"]
        if not db.get_session(sid):
            db.create_session(sid, source="delegate", parent_session_id=parent.session_id,
                              model_config={"_delegate_from": parent.session_id})
        child = _actor(db, sid, model=None)
        text, metadata = stage_mail_input(child, message, [])
        db.append_message(sid, "user", text, platform_message_id=message["message_id"],
                          display_kind="agent_message", display_metadata=metadata)
        with MailStore(child) as mail:
            mail.acknowledge_recorded()
        delivered.append(text)
        return child, text

    monkeypatch.setattr("tools.delegate_projects._build_child", build)
    return delivered


@pytest.mark.parametrize("status", ["active", "waiting"])
def test_open_mail_delivered_once_and_replay_cannot_unblock(worker, monkeypatch, status):
    actor, aid, sub = worker
    delivered = _record_delivery(actor, monkeypatch)
    with AssignmentStore(actor) as store:
        store.update(aid, status=status)
        sent = mail_action(actor, "message", sub, "Answer", event_id="evt")
        recover_project_work(actor)
        assert store.get(aid)["status"] == status
        store.update(aid, status="blocked")
        replay = mail_action(actor, "message", sub, "Answer", event_id="evt")
        assert replay["message_id"] == sent["message_id"]
        with pytest.raises(ValueError, match="different"):
            mail_action(actor, "message", sub, "Conflict", event_id="evt")
        assert store.get(aid)["status"] == "blocked"
    recover_project_work(actor)
    assert len(delivered) == 1 and "Answer" in delivered[0]
    assert _live(actor, sub) == []


@pytest.mark.parametrize("status", ["blocked", "paused", "done", "cancelled", "archived"])
def test_legacy_wakes_retired_without_parent_turn(worker, monkeypatch, status):
    actor, aid, sub = worker
    delivered = _record_delivery(actor, monkeypatch)
    db = actor._session_db
    sent = mail_action(actor, "message", sub, "Saved before restart")
    if status == "archived":
        project_action(actor, "archive", subagent_id=sub)
    else:
        with AssignmentStore(actor) as store:
            store.update(aid, status=status)

    # Recreate pre-upgrade unscoped mail and two pending attempts after the status transition.
    mid = sent["message_id"]
    with _transaction() as conn:
        conn.execute("UPDATE delegation_mail SET origin_json='{}' WHERE message_id=?", (mid,))
        for i in range(2):
            conn.execute(
                "INSERT INTO delegated_project_messages(message_id,subagent_id,assignment_id,event_key,"
                "content,origin_json,options_json,accepted_at) VALUES (?,?,?,?,?,'{}',?,1)",
                (f"old-{i}", sub, aid, f"mail-wake:{mid}:retry:{i}", "Wake",
                 json.dumps({"agent_mail_wake": True, "agent_mail_id": mid})),
            )
    assert _live(actor, sub) == [("pending", None, 0)] * 2
    restore_undelivered_completions(Queue())
    restore_undelivered_completions(Queue())
    assert _live(actor, sub) == []
    reason = "project_archived" if status == "archived" else "assignment_" + status
    rows = db._read_all("SELECT state,published,result_json FROM delegated_project_messages WHERE subagent_id=? "
                        "AND message_id LIKE 'old-%'", (sub,))
    assert [(r[0], r[1], json.loads(r[2])["reason"]) for r in rows] == [("cancelled", 1, reason)] * 2
    recover_project_work(actor)
    assert delivered == []
    assert db._read_one("SELECT content FROM delegation_mail WHERE message_id=?", (mid,))[0] == "Saved before restart"
    if status in {"blocked", "paused"}:
        dispatch(actor, {"action": "assignment", "op": "update", "assignment_id": aid, "status": "active"})
        assert len(delivered) == 1 and "Saved before restart" in delivered[0]
    else:
        with pytest.raises(ValueError, match="closed|Recipient"):
            mail_action(actor, "message", sub, "Too late")
    assert _live(actor, sub) == []


def test_hold_between_selection_and_insert_or_claim(worker, monkeypatch):
    from tools.async_delegation import _MAX_DELIVERY_ATTEMPTS
    from tools.delegate_mail_work import ensure_mail_input

    actor, aid, sub = worker
    delivered = _record_delivery(actor, monkeypatch)
    mail_action(actor, "message", sub, "Keep through holds")
    with ProjectStore(actor) as projects, AssignmentStore(actor) as assignments:
        project = projects.get(sub)
        enqueue = projects.enqueue

        def block_before_insert(*args, **kwargs):
            assignments.update(aid, status="blocked")
            return enqueue(*args, **kwargs)

        with monkeypatch.context() as race:
            race.setattr(projects, "enqueue", block_before_insert)
            assert ensure_mail_input(actor, projects, project) is None
        assert _live(actor, sub) == []
        for _ in range(_MAX_DELIVERY_ATTEMPTS):
            assignments.update(aid, status="active")
            mid = ensure_mail_input(actor, projects, project)
            assert projects.message(mid)["state"] == "pending"
            assignments.update(aid, status="blocked")
            assert projects.message(mid)["state"] == "cancelled"
        assignments.update(aid, status="active")
        mid = ensure_mail_input(actor, projects, project)
        claimed = projects.claim(project)
        assignments.update(aid, status="paused")
        assert projects.message(mid)["state"] == "running"
        projects.release(claimed)
        assert projects.message(mid)["state"] == "cancelled"
        assignments.update(aid, status="active")
    recover_project_work(actor)
    assert len(delivered) == 1 and "Keep through holds" in delivered[0]
    assert _live(actor, sub) == []


def test_shared_worker_resumes_mail_for_its_explicit_assignment(worker, monkeypatch):
    actor, default, sub = worker
    with AssignmentStore(actor) as store:
        other = store.open(title="Other", goal="Separate task")["assignment_id"]
        store.update(default, status="blocked")
        store.update(other, status="paused")
    peer = project_action(actor, "spawn", tasks=[{"goal": "Help", "project": "peer"}])["projects"][0]
    delivered = _record_delivery(actor, monkeypatch)
    sender = _actor(actor._session_db, peer["session_id"], _delegate_depth=1, _assignment_id=other)
    sent = mail_action(sender, "message", sub, "For the other task", event_id="peer")
    assert sent["pending_reason"] == "assignment_paused"
    assert mail_action(sender, "message", sub, "For the other task", event_id="peer")["message_id"] == sent["message_id"]
    assert _live(actor, sub) == []
    dispatch(actor, {"action": "assignment", "op": "update", "assignment_id": other, "status": "waiting"})
    assert len(delivered) == 1 and "For the other task" in delivered[0]
    with AssignmentStore(actor) as store:
        assert store.get(default)["status"] == "blocked"
