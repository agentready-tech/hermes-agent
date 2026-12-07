"""E2E: a profile retired from outside the live shared host stays dead (AGE-21).

Regression for the test-stand resurrection of 04.12: a profile directory removed with ``rm -rf``
next to the running ``--shared-profile-host`` multiplexer was recreated by its live writers
(``plugins_cadence``, SessionDB, the cron ticker), gained a ``state.db`` and was served again after
the host restarted. ``python -m hermes_runtime.profile_retire`` is run here as a separate process,
the way the provisioning Job runs it from another Pod: it reaches the host only through the shared
root (control socket + ``gateway.lock``).

Harness: the production entrypoint ``python -m hermes_runtime --shared-profile-host gateway run``
over a disposable root with two served profiles. A victim is retired with the host up (online
path), the host keeps ticking, then restarts; a second victim is retired with the host down
(offline path). After each: no directory, a tombstone, no ``agent:<name>:*`` routing rows in the
host's ``state.db``, and the restarted host serves only the survivor.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import time

import pytest

from tests.waiting import wait_until

REPO = Path(__file__).resolve().parents[2]
SURVIVOR, ONLINE, OFFLINE = ("env_" + c * 32 for c in "abc")
# The host is a foreground child (never detached) over a disposable HOME and root, reaped below.
pytestmark = [pytest.mark.platforms("linux", "macos"), pytest.mark.spawns_gateway_lookalike]


def _control(root: Path, verb: str, params: dict | None = None) -> dict | None:
    from gateway.control_socket import query_gateway_control
    return query_gateway_control(root, verb, params=params, timeout=5.0)


@pytest.fixture
def host(tmp_path):
    user = tmp_path / "user"
    root = user / ".hermes"
    (root / "profiles").mkdir(parents=True, mode=0o700)
    config = {"gateway": {"multiplex_profiles": True},
              "model": {"provider": "custom", "default": "local-stub", "base_url": "http://127.0.0.1:9/v1"},
              "auxiliary": {"title_generation": {"enabled": False}}}
    (root / "config.yaml").write_text(json.dumps(config))
    for name in (SURVIVOR, ONLINE, OFFLINE):
        home = root / "profiles" / name
        (home / "workspace").mkdir(parents=True)
        (home / "config.yaml").write_text(json.dumps(config))
        (home / ".env").write_text(f"FIXTURE_MARKER={name}\n")
    env = {k: os.environ[k] for k in ("PATH", "LANG", "TZ", "TMPDIR") if k in os.environ}
    env.update(HOME=str(user), HERMES_HOME=str(root), PYTHONPATH=str(REPO), PYTHONUNBUFFERED="1",
               OPENAI_API_KEY="loopback-only", HERMES_STATE_DB_GUARD_BYPASS="1")
    state = {"root": root, "env": env, "log": tmp_path / "host.log", "proc": None}
    try:
        yield state
    finally:
        _stop(state)


def _start(state, timeout: float = 120.0) -> dict:
    log = state["log"].open("a", encoding="utf-8")
    state["proc"] = subprocess.Popen(
        [sys.executable, "-m", "hermes_runtime", "--shared-profile-host", "gateway", "run", "--quiet"],
        cwd=str(state["root"]), env=state["env"], stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
    log.close()
    desc: dict = {}

    def ready() -> bool:
        nonlocal desc
        assert state["proc"].poll() is None, _tail(state)
        desc = _control(state["root"], "identify") or {}
        return desc.get("state") == "ready"

    wait_until(ready, timeout=timeout, interval=0.2, what="shared host ready")
    return desc


def _stop(state) -> None:
    proc = state["proc"]
    if proc is None or proc.poll() is not None:
        return
    proc.send_signal(signal.SIGINT)
    try:
        proc.wait(timeout=60)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)


def _tail(state, n: int = 4000) -> str:
    paths = (state["log"], *(state["root"] / "logs" / f for f in ("gateway.log", "errors.log", "agent.log")))
    return "\n".join(p.read_text(errors="replace")[-n:] for p in paths if p.exists())


def _served(desc: dict) -> set[str]:
    return {Path(entry["home"]).name for entry in desc.get("served_profiles", [])}


def _routing_keys(root: Path, name: str) -> tuple[list[str], list[str]]:
    """``agent:<name>:*`` keys in the host's ``gateway_routing`` and in its ``sessions.json`` mirror."""
    prefix = f"agent:{name}:"
    rows: list[str] = []
    if (root / "state.db").exists():
        with sqlite3.connect(f"file:{root / 'state.db'}?mode=ro", uri=True) as conn:
            rows = [r[0] for r in conn.execute("SELECT session_key FROM gateway_routing")]
    mirror_path = root / "sessions" / "sessions.json"
    mirror = json.loads(mirror_path.read_text()) if mirror_path.exists() else {}
    return sorted(k for k in rows if k.startswith(prefix)), sorted(k for k in mirror if k.startswith(prefix))


def _retire(state, name: str, *flags: str) -> dict:
    proc = subprocess.run([sys.executable, "-m", "hermes_runtime.profile_retire", "--root", str(state["root"]),
                           *flags, name],
                          cwd=str(REPO), env=state["env"], capture_output=True, text=True, timeout=180, check=False)
    assert proc.returncode == 0, (proc.stdout, proc.stderr, _tail(state))
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _heartbeat(root: Path, name: str) -> float:
    path = root / "profiles" / name / "cron" / "ticker_heartbeat"
    return path.stat().st_mtime if path.exists() else 0.0


def _assert_config_writer_cannot_recreate(root: Path, name: str) -> None:
    """A late config writer of the retired profile (the config.yaml.lock is taken first) is refused
    under the tombstone and leaves no directory behind."""
    from utils import atomic_roundtrip_yaml_update
    with pytest.raises(FileNotFoundError, match="Named profile home does not exist"):
        atomic_roundtrip_yaml_update(root / "profiles" / name / "config.yaml", "model.default", "late-write")
    assert not (root / "profiles" / name).exists()


def _assert_retired(root: Path, name: str) -> None:
    assert not (root / "profiles" / name).exists(), sorted(p.name for p in (root / "profiles" / name).rglob("*"))
    assert (root / "profiles" / ".deleted" / name).is_file()
    assert _routing_keys(root, name) == ([], [])


def test_retired_profile_is_not_recreated_by_live_writers_or_a_restart(host):
    root = host["root"]
    desc = _start(host)
    assert _served(desc) >= {SURVIVOR, ONLINE, OFFLINE}, desc
    # The victim is live: its own SessionDB and cron ticker write into its home.
    wait_until(lambda: _heartbeat(root, ONLINE) > 0, timeout=90, interval=0.2, what="victim cron tick")
    assert (root / "profiles" / ONLINE / "state.db").exists()
    # The host routes each profile's home lane in its state.db and the sessions.json mirror.
    for name in (SURVIVOR, ONLINE, OFFLINE):
        wait_until(lambda: all(_routing_keys(root, name)), timeout=30, interval=0.2, what=f"{name} routed")

    # The live host owns the root's gateway.lock: an offline purge can never run beside it.
    from gateway.runtime_ownership import OwnershipConflict, exclusive_maintenance
    with pytest.raises(OwnershipConflict), exclusive_maintenance([root]):
        pass

    # Online, as the deletion Job runs it: --keep-home first (the sandbox namespace goes in between),
    # then the full retire. The host serves the profile and holds its routing index in memory.
    assert _retire(host, ONLINE, "--keep-home") == {"profile": ONLINE, "tombstoned": True, "host": "unserved",
                                                    "identity": "purged", "home_removed": False}
    assert (root / "profiles" / ONLINE).is_dir() and ONLINE not in _served(_control(root, "identify") or {})
    assert _retire(host, ONLINE) == {"profile": ONLINE, "tombstoned": True, "host": "not_served",
                                     "identity": "purged", "home_removed": True}
    retired_at = time.time()
    _assert_retired(root, ONLINE)
    # The host's writers keep running: a full cron tick over the survivor, past one profile rescan.
    from gateway.run_profile_reconcile import _PROFILE_RESCAN_INTERVAL_SECS
    wait_until(lambda: _heartbeat(root, SURVIVOR) > retired_at
               and time.time() > retired_at + _PROFILE_RESCAN_INTERVAL_SECS + 1,
               timeout=150, interval=0.5, what="a survivor cron tick and a profile rescan after the retire")
    _assert_retired(root, ONLINE)
    _assert_config_writer_cannot_recreate(root, ONLINE)
    assert host["proc"].poll() is None, _tail(host)

    # Offline: host down, gateway.lock free — tombstone, local identity purge, rmtree.
    _stop(host)
    assert _retire(host, OFFLINE) == {"profile": OFFLINE, "tombstoned": True, "host": "absent",
                                      "identity": "local", "home_removed": True}
    _assert_retired(root, OFFLINE)
    _assert_config_writer_cannot_recreate(root, OFFLINE)

    # Restart: neither retired profile is served, recreated or re-routed.
    restarted = time.time()
    warnings = {name: f"profile {name!r} has no resolvable home" for name in (ONLINE, OFFLINE)}
    before = {name: _tail(host, n=10**9).count(text) for name, text in warnings.items()}
    desc = _start(host)
    assert _served(desc) & {ONLINE, OFFLINE} == set() and SURVIVOR in _served(desc), desc
    wait_until(lambda: _heartbeat(root, SURVIVOR) > restarted, timeout=150, interval=0.5,
               what="survivor cron tick after restart")
    for name in (ONLINE, OFFLINE):
        _assert_retired(root, name)
    assert all(_routing_keys(root, SURVIVOR)), "the survivor's routing must be left alone"
    after = {name: _tail(host, n=10**9).count(text) for name, text in warnings.items()}
    assert after == before, f"a retired profile's routing survived the restart\n{_tail(host)}"

    # Retiring again is a clean no-op for a profile that is already gone.
    again = _retire(host, ONLINE)
    assert (again["host"], again["home_removed"]) == ("not_served", True)
