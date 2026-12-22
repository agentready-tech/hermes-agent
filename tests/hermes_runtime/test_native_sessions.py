"""Managed home continuity must not capture independent native sessions."""

import asyncio
import sqlite3
import tempfile
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

import pytest


def test_managed_home_closes_profile_database_connections(tmp_path, monkeypatch):
    from hermes_runtime.adapters import hermes, state
    from hermes_state import SessionDB

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(hermes, "_home", tmp_path)
    with SessionDB(tmp_path / "state.db") as db:
        db.create_session(state.HOME_SESSION_ID, source="agentready")
        db.end_session(state.HOME_SESSION_ID, "compression")
        db.create_session("compressed", source="agentready", parent_session_id=state.HOME_SESSION_ID)

    opened = []
    with ExitStack() as cleanup:
        def record_connection(*args, **kwargs):
            connection = sqlite3.connect(*args, **kwargs)
            cleanup.callback(connection.close)
            opened.append(connection)
            return connection

        monkeypatch.setattr(state, "sqlite3", SimpleNamespace(connect=record_connection))
        state.ensure_home_head()
        assert state.current_home_session_id() == "compressed"
        assert state.belongs_to_home_lineage("compressed")
        for connection in opened:
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                connection.execute("SELECT 1")


def test_home_lineage_keeps_delegations_and_branches_independent(monkeypatch):
    from hermes_runtime.adapters import hermes
    from hermes_runtime.adapters.state import belongs_to_home_lineage, ensure_home_session
    from hermes_state import SessionDB

    with tempfile.TemporaryDirectory(prefix="ar-") as directory:
        home = Path(directory)
        monkeypatch.setenv("HERMES_HOME", directory)
        monkeypatch.setattr("hermes_state.DEFAULT_DB_PATH", home / "state.db")
        monkeypatch.setattr(hermes, "_home", home)
        ensure_home_session()
        db = SessionDB()
        try:
            db.create_session("delegate", source="subagent", parent_session_id="agentready_home",
                              model_config={"_delegate_from": "agentready_home"})
            db.create_session("branch", source="cli", parent_session_id="agentready_home",
                              model_config={"_branched_from": "agentready_home"})
            db.create_session("fresh", source="cli")
            for sid in ("delegate", "branch", "fresh"):
                db.append_message(sid, "user", "Independent work: " + sid)
                assert not belongs_to_home_lineage(sid), sid
                assert db.resolve_resume_session_id(sid) == sid
            db.end_session("agentready_home", "compression")
            db.create_session("compressed", source="agentready", parent_session_id="agentready_home")
            assert belongs_to_home_lineage("compressed")
            # Child kind remains authoritative even if its parent was subsequently compressed.
            assert not belongs_to_home_lineage("delegate")
            assert not belongs_to_home_lineage("branch")
        finally:
            db.close()


@pytest.mark.parametrize("command", ["reset", "resume", "branch"])
def test_managed_gateway_keeps_native_manual_session_commands(monkeypatch, command):
    from hermes_runtime.adapters import hermes
    from gateway.slash_commands_session import GatewaySessionCommandsMixin
    from hermes_constants import get_hermes_home

    class NativeResetBoundary(Exception):
        pass

    def session_key(source):
        raise NativeResetBoundary()

    host = SimpleNamespace(_session_db=None, _session_key_for_source=session_key,
                           _session_db_unavailable_reply=lambda: "Native session storage unavailable")
    event = SimpleNamespace(source=object())
    handler = getattr(GatewaySessionCommandsMixin, "_handle_" + command + "_command")
    for managed in (False, True):
        monkeypatch.setattr(hermes, "_home", Path(get_hermes_home()).resolve() if managed else None)
        if command == "reset":
            with pytest.raises(NativeResetBoundary):
                asyncio.run(handler(host, event))
        else:
            assert asyncio.run(handler(host, event)) == "Native session storage unavailable"


@pytest.mark.parametrize("count", [0, 1, 2])
def test_deferred_completion_during_turn_cleanup_wakes_once(tmp_path, monkeypatch, count):
    from queue import Queue

    from hermes_runtime.adapters import hermes, state, turns
    from hermes_runtime.adapters.startup import _wake_inbox
    from hermes_runtime.adapters.tool_operations import ToolOperationStore
    from tools.process_registry import process_registry

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr("hermes_state.DEFAULT_DB_PATH", tmp_path / "state.db")
    monkeypatch.setattr(hermes, "_home", tmp_path)
    state.ensure_home_session()
    queue = Queue()
    monkeypatch.setattr(process_registry, "completion_queue", queue)
    agent = SimpleNamespace(session_id="agentready_home")
    store = ToolOperationStore(tmp_path)

    def complete_during_cleanup(errors):
        assert turns.home_turn_active()
        assert not agent._agentready_active_turn.accepting
        for operation in operations:
            store.complete(operation, "browser result")
        assert queue.empty()

    def proceed(*args, **kwargs):
        agent._agentready_active_turn.defer_browser_cleanup("browser", complete_during_cleanup)
        return {"completed": True, "final_response": "sent"}

    operations = []
    for i in range(count):
        row, _ = store.admit(agent.session_id, f"uid-{i}", f"call-{i}", "browser_exec", {}, f"browser-{i}", "group")
        operations.append(row["operation_id"])
        store.defer(row["operation_id"])
    result = turns.run_conversation(agent, proceed, "check")
    assert result["final_response"] == "sent"
    assert len(store.inbox.pending()) == count
    assert queue.qsize() == int(count > 0)
    assert not _wake_inbox(store.inbox)
    with store.inbox.transaction() as conn:
        assert conn.execute("SELECT COUNT(*) FROM async_delegations").fetchone()[0] == int(count > 0)
