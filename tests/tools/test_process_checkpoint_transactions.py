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


_SANDBOX_OWNERSHIP_WORKER = """
import json
from pathlib import Path
import sys

from hermes_constants import get_hermes_home
from tests.waiting import wait_until
from tools.environments import network_transport
from tools.environments.kubernetes_lifecycle import SandboxLifecycle
from tools.process_registry import ProcessRegistry

action, namespace, session_id = sys.argv[1:]
home = get_hermes_home()
lifecycle = SandboxLifecycle(home, "kubectl", namespace, 300)
network_transport.on_demand_sandbox_lifecycle = lambda: lifecycle
registry = ProcessRegistry()
registry._kubernetes_job_poller = lambda _: None
session = None
if action != "unregistered-writer":
    assert registry.recover_from_checkpoint() == 1
    session = registry.get(session_id)

def transfer(owner):
    return registry.transfer_ownership(session_id, from_owner="child", to_owner=owner,
                                       to_task_id=f"{owner}-task", to_session_key=f"{owner}-chat",
                                       note="process handoff")

if action == "commit":
    assert session.owner_task_id == "child"
    session.parent_session_id = "parent-db"
    assert transfer("parent") is session
else:
    rejected = None
    if action != "recover":
        assert session is None or session.owner_task_id == "child"
        (home / "worker-ready").touch()
        wait_until((home / "handoff-committed").exists, timeout=10)
        if action == "stale-handoff":
            rejected = transfer("other-parent") is None
        else:
            unrelated = registry.spawn_local("printf 'unrelated'", task_id="unrelated")
            result = registry.wait(unrelated.id, timeout=5)
            assert result["status"] == "exited" and result["exit_code"] == 0, result
    print(json.dumps(None if session is None else [session.owner_task_id, session.task_id, session.session_key,
                                                   session.parent_session_id, session.handoff_note, rejected]))
"""


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("action", ["ordinary-checkpoint", "stale-handoff", "unregistered-writer"])
def test_sandbox_handoff_survives_another_interpreters_checkpoint(tmp_path, action):
    from dataclasses import asdict
    import subprocess
    import sys

    from tests.waiting import wait_until
    from tools.environments.kubernetes_lifecycle import SandboxLifecycle
    from tools.process_registry_kubernetes import SandboxJob

    suffix = "a" * 32
    home = tmp_path / ("env_" + suffix)
    namespace = "agentsee-a-" + suffix
    lifecycle = SandboxLifecycle(home, "kubectl", namespace, 300)
    lifecycle.root.mkdir(parents=True, mode=0o700)
    (home / "base-plan.json").write_text(json.dumps({"items": [{
        "kind": "RoleBinding", "metadata": {"name": "shared-hermes-sandbox", "namespace": namespace},
        "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "agentsee-sandbox-runtime"},
    }]}))
    job_id = "proc_123456789abc"
    job = SandboxJob(job_id, "uid", "container-id", f"/tmp/hermes_bg_{job_id}", {  # no-tmp: ok — remote supervisor token
        "command": "fixture sandbox job", "started_at": time.time(), "task_id": "child-task",
        "owner_task_id": "child", "session_key": "child-chat", "parent_session_id": "child-db",
    })
    lifecycle._write_private_json(lifecycle.root / job.path, asdict(job))
    env = {**os.environ, "HERMES_HOME": str(home)}

    def args(operation):
        return [sys.executable, "-c", _SANDBOX_OWNERSHIP_WORKER, operation, namespace, job_id]

    stale = subprocess.Popen(args(action), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        wait_until(lambda: (home / "worker-ready").exists() or stale.poll() is not None,
                   timeout=10, what="the second interpreter recovered the sandbox session")
        assert stale.poll() is None, stale.communicate(timeout=2)
        subprocess.run(args("commit"), env=env, capture_output=True, check=True, timeout=10)
        path = home / "processes.json"
        assert json.loads(path.read_bytes())[0]["owner_task_id"] == "parent"
        (home / "handoff-committed").touch()
        stdout, stderr = stale.communicate(timeout=12)
        assert stale.returncode == 0, stderr
        expected = ["parent", "parent-task", "parent-chat", "parent-db", "process handoff"]
        expected_worker = None if action == "unregistered-writer" else [*expected, action == "stale-handoff" or None]
        assert json.loads(stdout) == expected_worker
        persisted = {entry["session_id"]: entry for entry in json.loads(path.read_bytes())}
        entry = persisted[job_id]
        assert [entry[key] for key in ("owner_task_id", "task_id", "session_key", "parent_session_id", "handoff_note")] == expected
        recovered = subprocess.check_output(args("recover"), env=env, text=True, timeout=10)
        assert json.loads(recovered) == [*expected, None]
        assert entry["owner_version"] == 1
    finally:
        if stale.poll() is None:
            stale.kill()
        stale.communicate(timeout=5)
