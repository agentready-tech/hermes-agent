"""Finish checks and durable receipts at the managed home turn boundary."""

import threading
from types import SimpleNamespace

import pytest

from hermes_runtime.adapters.assignments_turn import review_open_assignments, run_turn_segment
from hermes_runtime.adapters.inbox import HomeInbox
from hermes_runtime.adapters.tool_operations import ToolOperationStore
from tests.hermes_runtime.test_assignments import _actor, _assignment
from tools.assignments import _transaction, assignment, finish_state

pytest_plugins = ["tests.hermes_runtime.test_main_schedule_tools"]


@pytest.mark.parametrize("source", ["running", "completed", "inbox", "pending", "wakeup"])
def test_finish_waits_for_delivery(main_home, source, monkeypatch):
    home, db = main_home
    actor = _actor(db)
    aid = _assignment(actor, "open", title="Investigate")["assignment_id"]
    turn = actor._agentready_active_turn = SimpleNamespace(pending=[], wakeup=threading.Event())
    if source in {"running", "completed"}:
        operations = ToolOperationStore(home)
        row, _ = operations.admit(actor.session_id, "uid", "call", "browser_exec", {}, "browser", "group")
        operations.defer(row["operation_id"])
        if source == "completed":
            monkeypatch.setattr("hermes_runtime.adapters.turns.forward_to_active_turn", lambda content: True)
            operations.complete(row["operation_id"], {"ok": True})
            assert HomeInbox().pending()
    elif source == "inbox":
        HomeInbox().enqueue("Clarification")
    elif source == "pending":
        turn.pending.append(("input", "Clarification"))
    else:
        turn.wakeup.set()

    def proceed(prompt, **kwargs):
        actor._touched_assignment_ids = {aid}
        assert review_open_assignments(actor) is None
        return {"completed": True}

    db.append_message(actor.session_id, "user", "Work", platform_message_id="start")
    run_turn_segment(actor, proceed, "Work", persist_user_platform_id="start")
    with _transaction() as conn:
        data = assignment(conn, aid)
        assert data["idle_count"] == 0
        assert finish_state(conn, data, turn=turn) == "wait"
        if source not in {"pending", "wakeup"}:
            assert finish_state(conn, data) == "wait"


def test_unrelated_operation_does_not_mask_stagnation(main_home):
    home, db = main_home
    actor = _actor(db)
    aid = _assignment(actor, "open", title="Investigate")["assignment_id"]
    operations = ToolOperationStore(home)
    row, _ = operations.admit("sibling", "uid", "call", "browser_exec", {}, "browser", "group")
    operations.defer(row["operation_id"])
    actor._touched_assignment_ids = {aid}
    assert "[Assignment check]" in review_open_assignments(actor)
