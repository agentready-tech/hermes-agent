"""AGE-45: mailbox receipts survive holds without blocking deployment."""

import json

import pytest

from tests.hermes_runtime.test_assignments import _actor, _inline_workers
from tools.assignments import AssignmentStore, dispatch
from tools.delegate_mail import mail_action
from tools.delegate_mail_store import MailStore
from tools.delegate_project_recovery import publish_recovery_wakeups
from tools.delegate_project_store import ProjectStore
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
