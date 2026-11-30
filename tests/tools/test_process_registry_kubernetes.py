"""Detached sandbox commands register before dispatch and fence PID and token reuse."""

import json
from pathlib import Path
import shlex
import subprocess
import sys

import pytest

from tools.process_registry_kubernetes import _REMOTE
from tests.waiting import wait_until


@pytest.mark.platforms("linux")
def test_supervisor_publishes_remote_token_before_dispatch_and_kills_only_same_start_time(tmp_path):
    prefix = tmp_path / "job"
    record = prefix.with_suffix(".pid")
    effect = tmp_path / "effect"

    def remote(mode, *args):
        result = subprocess.run([sys.executable, "-c", _REMOTE, mode, str(prefix), *args],
                                capture_output=True, check=True, timeout=5)
        return json.loads(result.stdout) if result.stdout.strip() else None

    code = f"test -s {shlex.quote(str(record))} && printf once > {shlex.quote(str(effect))} && exec sleep 300"
    remote("launch", _REMOTE, code)
    wait_until(effect.exists, timeout=5)
    assert effect.read_text() == "once"
    status = remote("poll")
    assert status["running"] and status["pid"]
    pid, start = json.loads(record.read_text())
    assert pid == status["pid"] and start
    try:
        record.write_text(json.dumps([pid, "0"]))
        assert not remote("kill")["running"]
        assert Path(f"/proc/{pid}").exists()
    finally:
        record.write_text(json.dumps([pid, start]))
        remote("kill")
    wait_until(lambda: not remote("poll")["running"], timeout=5)


@pytest.mark.platforms("posix")
def test_reconciliation_closes_an_ambiguous_spawn_token_before_a_late_supervisor_can_run(tmp_path):
    prefix = tmp_path / "job"
    command = [sys.executable, "-c", _REMOTE]
    result = subprocess.run([*command, "reconcile", str(prefix)], capture_output=True,
                            timeout=5, check=True)
    assert json.loads(result.stdout) == {"running": False, "pid": None, "pending": False, "code": -1}
    effect = tmp_path / "must-not-exist"
    subprocess.run([*command, "supervise", str(prefix), f"touch {shlex.quote(str(effect))}"],
                   timeout=5, check=True)
    assert not effect.exists()
    assert not prefix.with_suffix(".pid").exists()
