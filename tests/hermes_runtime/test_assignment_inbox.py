"""Finish checks and durable receipts at the managed home turn boundary."""

import threading
from types import SimpleNamespace

import pytest

from agent.agent_runtime_helpers import repair_message_sequence_with_cursor
from hermes_runtime.adapters.assignments_turn import review_open_assignments, run_turn_segment
from hermes_runtime.adapters.inbox import HomeInbox
from hermes_runtime.adapters.tool_operations import ToolOperationStore
from hermes_runtime.events import event_prompt
from tests.hermes_runtime.test_assignments import _actor, _assignment
from tools.assignments import AssignmentStore, _transaction, assignment, finish_state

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


@pytest.mark.parametrize("human", [True, False])
def test_tool_boundary_receipts_and_approval(main_home, human):
    from agent.session_persistence import _db_flush_collect, _db_flush_write
    from hermes_runtime.adapters.turns import ActiveHomeTurn, after_tool_group

    _, db = main_home
    actor = _actor(db)
    aid = _assignment(actor, "open", title="Release", requires_human=True, revision="H2")["assignment_id"]
    inbox = HomeInbox()
    first, _ = inbox.enqueue(event_prompt("Done", "tool_operation", "op-1", {}))
    second, _ = inbox.enqueue(event_prompt("Approve", "telegram", "telegram:42", {"internal": not human}))
    turn = actor._agentready_active_turn = ActiveHomeTurn()
    try:
        messages = []
        after_tool_group(actor, messages)
        repair_message_sequence_with_cursor(actor, messages)
        assert actor._assignment_human is human
        with AssignmentStore(actor) as store:
            if human:
                assert store.update(aid, human_approved=True, revision="H2")["human_input"] == 1
            else:
                with pytest.raises(ValueError, match="Human confirmation"):
                    store.update(aid, human_approved=True, revision="H2")
        assert len(messages) == 1
        rows, batch = _db_flush_collect(actor, messages, None)
        _db_flush_write(actor, rows, batch, messages)
        saved = db.get_messages_as_conversation(actor.session_id)[-1]["display_metadata"]
        assert saved["agentready_inbox_ids"] == [first, second]
        assert bool(saved.get("model_only")) is not human
    finally:
        turn.finish(result={})
    assert inbox.pending() == []


def test_late_receipt_on_already_flushed_user_preserves_reactions(main_home):
    from agent.session_persistence import _db_flush_collect, _db_flush_write

    _, db = main_home
    actor = _actor(db)
    inbox = HomeInbox()
    first, _ = inbox.enqueue("Done")
    messages = [{"role": "user", "content": "Done", "platform_message_id": first,
                 "display_metadata": {"agentready_inbox_ids": [first], "model_only": True}}]
    rows, batch = _db_flush_collect(actor, messages, None)
    _db_flush_write(actor, rows, batch, messages)
    actor._last_flushed_db_idx = 1
    row_id = messages[0]["_row_id"]
    with _transaction() as conn:
        conn.execute("""UPDATE messages SET display_metadata=json_set(display_metadata,
                     '$.reactions',json('[{"emoji":"ok"}]')) WHERE id=?""", (row_id,))
    second, _ = inbox.enqueue("Approved")
    messages.append({"role": "user", "content": "Approved", "platform_message_id": second,
                     "display_metadata": {"agentready_inbox_ids": [second]}})
    repair_message_sequence_with_cursor(actor, messages)
    rows, batch = _db_flush_collect(actor, messages, None)
    _db_flush_write(actor, rows, batch, messages)
    saved = db.get_messages_as_conversation(actor.session_id)[-1]
    assert saved["content"] == "Done\n\nApproved"
    assert saved["display_metadata"] == {"agentready_inbox_ids": [first, second], "reactions": [{"emoji": "ok"}]}
    inbox.acknowledge_recorded()
    assert inbox.pending() == []


def test_consumed_tool_completion_does_not_mask_stagnation(main_home, monkeypatch):
    from hermes_runtime.adapters.turns import ActiveHomeTurn, after_tool_group

    home, db = main_home
    actor = _actor(db)
    aid = _assignment(actor, "open", title="Investigate")["assignment_id"]
    operations = ToolOperationStore(home)
    row, _ = operations.admit(actor.session_id, "uid", "call", "browser_exec", {}, "browser", "group")
    operations.defer(row["operation_id"])
    monkeypatch.setattr("hermes_runtime.adapters.turns.forward_to_active_turn", lambda content: True)
    operations.complete(row["operation_id"], {"ok": True})
    turn = actor._agentready_active_turn = ActiveHomeTurn()
    try:
        messages = []
        after_tool_group(actor, messages)
        db.append_messages_batch(actor.session_id, messages)
        with _transaction() as conn:
            assert finish_state(conn, assignment(conn, aid), turn=turn) == "work"
    finally:
        turn.finish(result={})
    assert not HomeInbox().pending()
    actor._agentready_active_turn = None
    actor._touched_assignment_ids = {aid}
    assert "[Assignment check]" in review_open_assignments(actor)


@pytest.mark.parametrize("source", ["subagent", "tool", "cron"])
def test_child_operation_does_not_belong_to_home(main_home, source):
    home, db = main_home
    actor = _actor(db)
    aid = _assignment(actor, "open", title="Investigate")["assignment_id"]
    db.create_session("child", source, parent_session_id=actor.session_id)
    operations = ToolOperationStore(home)
    row, _ = operations.admit("child", "uid", "call", "browser_exec", {}, "browser", "group")
    operations.defer(row["operation_id"])
    actor._touched_assignment_ids = {aid}
    assert "[Assignment check]" in review_open_assignments(actor)


def test_plain_user_unhides_persisted_model_only_row_without_receipts(main_home):
    from agent.session_persistence import _db_flush_collect, _db_flush_write

    _, db = main_home
    actor = _actor(db)
    messages = [{"role": "user", "content": "Internal", "display_metadata": {"model_only": True}}]
    rows, batch = _db_flush_collect(actor, messages, None)
    _db_flush_write(actor, rows, batch, messages)
    actor._last_flushed_db_idx = 1
    messages.append({"role": "user", "content": "Visible"})
    repair_message_sequence_with_cursor(actor, messages)
    rows, batch = _db_flush_collect(actor, messages, None)
    _db_flush_write(actor, rows, batch, messages)
    saved = db.get_messages_as_conversation(actor.session_id)[-1]
    assert saved["content"] == "Internal\n\nVisible"
    assert not (saved.get("display_metadata") or {}).get("model_only")


def test_historical_invalid_metadata_does_not_block_inbox_ack(main_home):
    _, db = main_home
    actor = _actor(db)
    with _transaction() as conn:
        conn.execute("UPDATE messages SET display_metadata='invalid' WHERE role='user'")
    inbox = HomeInbox()
    identity, _ = inbox.enqueue("Clarify")
    db.append_message(actor.session_id, "user", "Unrelated", display_metadata={"agentready_inbox_ids": identity})
    inbox.acknowledge_recorded()
    assert inbox.pending() == [(identity, "Clarify")]


def test_home_waits_for_compression_continuation_but_not_closed_sibling(main_home):
    home, db = main_home
    actor = _actor(db)
    aid = _assignment(actor, "open", title="Investigate")["assignment_id"]
    db.end_session(actor.session_id, "compression")
    for sid in ("old", "tip"):
        db.create_session(sid, "agentready", parent_session_id=actor.session_id)
    db.end_session("old", "ws_orphan_reap")
    operations = ToolOperationStore(home)
    for sid, expected in (("old", "work"), ("tip", "wait")):
        row, _ = operations.admit(sid, sid, sid, "browser_exec", {}, sid, "group")
        operations.defer(row["operation_id"])
        with _transaction() as conn:
            assert finish_state(conn, assignment(conn, aid)) == expected


def test_new_input_between_nudge_and_accounting_prevents_idle_charge(main_home):
    _, db = main_home
    actor = _actor(db)
    aid = _assignment(actor, "open", title="Investigate")["assignment_id"]
    db.append_message(actor.session_id, "user", "Work", platform_message_id="start")

    def proceed(prompt, **kwargs):
        actor._touched_assignment_ids = {aid}
        assert "[Assignment check]" in review_open_assignments(actor)
        HomeInbox().enqueue("Clarify")
        return {"completed": True}

    run_turn_segment(actor, proceed, "Work", persist_user_platform_id="start")
    with _transaction() as conn:
        assert assignment(conn, aid)["idle_count"] == 0
    assert [content for _, content in HomeInbox().pending()] == ["Clarify"]
