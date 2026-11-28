"""Process checkpoint retries and handoffs share one transaction boundary."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
from threading import Event, current_thread
import time

import pytest

from hermes_cli.active_sessions import _FileLock
from tools.process_registry import ProcessRegistry, ProcessSession, _checkpoint_path


def _live_checkpoint():
    registry = ProcessRegistry()
    session = ProcessSession(id="proc_live", command="existing process", pid=os.getpid(),
                             started_at=time.time(), task_id="child-task", owner_task_id="child",
                             session_key="child-chat", pid_scope="host")
    registry._running[session.id] = session
    registry._write_checkpoint()
    return registry, session


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("unreadable_writes", [False, True])
def test_spawn_recovers_deferred_live_checkpoint_without_manual_retry(monkeypatch, unreadable_writes):
    _, live = _live_checkpoint()
    path = _checkpoint_path()
    original = path.read_bytes()
    read_text = Path.read_text
    remaining = 4 if unreadable_writes else 2

    def fail_reads(self, *args, **kwargs):
        nonlocal remaining
        if self == path and remaining:
            remaining -= 1
            raise OSError("fixture disk unavailable")
        return read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_reads)
    registry = ProcessRegistry()
    assert registry.recover_from_checkpoint() == 0
    assert path.read_bytes() == original
    spawned = []
    try:
        spawned.append(registry.spawn_local("exec sleep 30", task_id="new"))
        if unreadable_writes:
            assert path.read_bytes() == original
            spawned.append(registry.spawn_local("exec sleep 30", task_id="another"))
        ids = {live.id, *(session.id for session in spawned)}
        assert {entry["session_id"] for entry in json.loads(path.read_bytes())} == ids
        assert {session_id for session_id in ids if registry.poll(session_id)["status"] == "running"} == ids
    finally:
        for session in spawned:
            registry.kill_process(session.id)


def _handoff(registry, session):
    return registry.transfer_ownership(session.id, from_owner="child", to_owner="parent",
                                       to_task_id="parent-task", to_session_key="parent-chat",
                                       note="handoff receipt")


def test_concurrent_checkpoint_writer_cannot_overwrite_committed_handoff(monkeypatch):
    registry, session = _live_checkpoint()
    path = _checkpoint_path()
    waiting, allow_old_writer = Event(), Event()
    enter = _FileLock.__enter__

    def delay_old_writer(self):
        if self.path == path.with_name(path.name + ".lock") and current_thread().name.startswith("old-checkpoint"):
            waiting.set()
            assert allow_old_writer.wait(5)
        return enter(self)

    monkeypatch.setattr(_FileLock, "__enter__", delay_old_writer)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="old-checkpoint") as worker:
        old = worker.submit(registry._write_checkpoint)
        try:
            assert waiting.wait(5)
            assert _handoff(registry, session) is session
        finally:
            allow_old_writer.set()
        old.result(timeout=5)

    record, = json.loads(path.read_bytes())
    assert (record["owner_task_id"], record["task_id"], record["session_key"]) == (
        "parent", "parent-task", "parent-chat")
    assert session.owner_task_id == "parent"


def test_handoff_checkpoint_write_error_rejects_transfer_and_restores_owner(monkeypatch):
    registry, session = _live_checkpoint()
    path = _checkpoint_path()
    original = path.read_bytes()

    def fail_write(*args, **kwargs):
        raise OSError("fixture disk unavailable")

    monkeypatch.setattr("utils.atomic_json_write", fail_write)
    assert _handoff(registry, session) is None
    assert (session.owner_task_id, session.task_id, session.session_key, session.handoff_note) == (
        "child", "child-task", "child-chat", "")
    assert path.read_bytes() == original
