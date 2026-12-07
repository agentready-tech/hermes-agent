"""``hermes_runtime.profile_retire``: exit codes, idempotency and path safety (AGE-21).

The host here is absent unless a test answers the control verbs itself; the live multiplexed host is
exercised end to end in ``test_profile_retire_e2e.py``.
"""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from hermes_runtime import profile_retire

NAME = "env_" + "a" * 32
REPO = Path(profile_retire.__file__).resolve().parents[1]
_HOLDER = (
    "import sys\nfrom pathlib import Path\nfrom gateway.runtime_ownership import process_ownership\n"
    "home = Path(sys.argv[1])\nprocess_ownership.reserve([home])\nprint('held', flush=True)\n"
    "sys.stdin.readline()\nprocess_ownership.release(home)\n")


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    root = tmp_path / ".hermes"
    (root / "profiles").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(root))
    return root


def _profile(root: Path, name: str = NAME) -> Path:
    home = root / "profiles" / name
    (home / "workspace").mkdir(parents=True)
    (home / "config.yaml").write_text("model:\n  default: fixture\n")
    return home


def _entry(key: str) -> dict:
    return {"session_key": key, "session_id": "s_" + key.split(":")[1][-6:] + "_" + key.split(":")[-1],
            "created_at": "2026-12-01T00:00:00+00:00", "updated_at": "2026-12-01T00:00:00+00:00",
            # The managed home lane as the host writes it: decodable only with ``agentready`` registered.
            "platform": "agentready", "origin": {"platform": "agentready", "chat_id": "agentready_home",
                                                 "chat_type": "dm", "user_id": "agentready-main",
                                                 "profile": key.split(":")[1]}}


def _seed_routing(root: Path, entries: dict[str, dict]) -> None:
    """Rows in the host's ``gateway_routing`` and its legacy ``sessions/sessions.json`` mirror."""
    from hermes_state import SessionDB
    db = SessionDB(db_path=root / "state.db")
    scope = str((root / "sessions").resolve())  # the host store's scope: its resolved sessions_dir
    try:
        for key, entry in entries.items():
            db.save_gateway_routing_entry(key, json.dumps(entry), scope=scope)
    finally:
        db.close()
    (root / "sessions").mkdir(exist_ok=True)
    (root / "sessions" / "sessions.json").write_text(json.dumps({"_README": "mirror", **entries}))


def _stores(root: Path) -> tuple[dict[str, str], dict]:
    """``gateway_routing`` rows and the raw ``sessions.json`` document."""
    with sqlite3.connect(root / "state.db") as conn:
        rows = dict(conn.execute("SELECT session_key, entry_json FROM gateway_routing"))
    return rows, json.loads((root / "sessions" / "sessions.json").read_text())


def _run(root: Path, *args: str) -> tuple[int, str, str]:
    import os
    # The child's HOME is this test's tmp dir, so its root state.db is not a live install's.
    env = {**os.environ, "HERMES_HOME": str(root), "HOME": str(root.parent), "HERMES_STATE_DB_GUARD_BYPASS": "1"}
    proc = subprocess.run([sys.executable, "-m", "hermes_runtime.profile_retire", "--root", str(root), *args],
                          cwd=str(REPO), env=env, capture_output=True, text=True, timeout=120, check=False)
    return proc.returncode, proc.stdout, proc.stderr


@pytest.mark.parametrize("name", ["env_" + "A" * 32, "env_abc", "../" + NAME, "default", NAME + "/x", ""])
def test_unsafe_name_exits_2_and_touches_nothing(root, name):
    code, out, _ = _run(root, name)
    assert code == 2 and out == ""
    assert sorted(p.name for p in (root / "profiles").iterdir()) == []


def test_symlinked_profile_or_tombstone_dir_exits_2(root, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "profiles" / NAME).symlink_to(outside, target_is_directory=True)
    assert _run(root, NAME)[0] == 2
    (root / "profiles" / NAME).unlink()
    (root / "profiles" / ".deleted").symlink_to(outside, target_is_directory=True)
    assert _run(root, NAME)[0] == 2
    assert list(outside.iterdir()) == []


def test_missing_profiles_root_exits_2(tmp_path):
    root = tmp_path / ".hermes"
    root.mkdir()
    assert _run(root, NAME)[0] == 2
    assert not (root / "profiles").exists()


OTHER = "env_" + "b" * 32
# Another profile's lane on a platform this process has never registered (a plugin's): it must
# survive as data in both stores, never be decoded and dropped.
FOREIGN_KEY = f"agent:{OTHER}:plugin-chat:dm:7"
FOREIGN = {**_entry(FOREIGN_KEY), "platform": "plugin-chat",
           "origin": {"platform": "plugin-chat", "chat_id": "7", "chat_type": "dm", "profile": OTHER}}


def _seed_victim_and_foreign(root: Path) -> dict[str, dict]:
    entries = {f"agent:{NAME}:agentready:home": _entry(f"agent:{NAME}:agentready:home"),
               f"agent:{NAME}:telegram:dm:1": _entry(f"agent:{NAME}:telegram:dm:1"),
               f"agent:{OTHER}:agentready:home": _entry(f"agent:{OTHER}:agentready:home"),
               FOREIGN_KEY: FOREIGN}
    _seed_routing(root, entries)
    return entries


def test_absent_host_purges_only_the_victims_keys_and_repeats_clean(root):
    home = _profile(root)
    entries = _seed_victim_and_foreign(root)
    rows_before, mirror_before = _stores(root)

    code, out, err = _run(root, NAME)
    assert code == 0, err
    assert json.loads(out.strip().splitlines()[-1]) == {
        "profile": NAME, "tombstoned": True, "host": "absent", "identity": "local", "home_removed": True}
    assert not home.exists() and (root / "profiles" / ".deleted" / NAME).is_file()
    rows, mirror = _stores(root)
    survivors = [k for k in entries if not k.startswith(f"agent:{NAME}:")]
    assert rows == {k: rows_before[k] for k in survivors}
    assert mirror == {k: mirror_before[k] for k in ["_README", *survivors]}
    assert (root / "sessions" / "sessions.json").stat().st_mode & 0o777 == 0o600

    code, out, _ = _run(root, NAME)  # already retired: tombstone present, directory gone
    assert code == 0 and json.loads(out.strip().splitlines()[-1])["home_removed"] is True
    assert _stores(root) == (rows, mirror)


def test_offline_purge_opens_no_other_profiles_store(root, monkeypatch):
    _profile(root)
    other = _profile(root, OTHER)
    from hermes_state import SessionDB
    SessionDB(db_path=other / "state.db").close()
    _seed_victim_and_foreign(root)
    opened = []
    real_init = SessionDB.__init__

    def spy(self, db_path=None, *args, **kwargs):
        opened.append(Path(db_path).resolve() if db_path else None)
        real_init(self, db_path, *args, **kwargs)

    monkeypatch.setattr(SessionDB, "__init__", spy)
    profile_retire.retire_shared_profile(root, NAME)
    assert opened and set(opened) == {(root / "state.db").resolve()}


def test_silent_host_holding_the_root_lock_exits_4_and_rewrites_nothing(root):
    home = _profile(root)
    _seed_victim_and_foreign(root)
    before = _stores(root)
    holder = subprocess.Popen([sys.executable, "-c", _HOLDER, str(root)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True, cwd=str(REPO))
    try:
        assert holder.stdout.readline().strip() == "held"  # a host owns the root, its socket is gone
        code, out, err = _run(root, "--owner-timeout", "1", NAME)
        assert code == 4 and out == "" and "gateway.lock" in err
        assert _stores(root) == before and home.is_dir()
    finally:
        holder.stdin.write("\n")
        holder.stdin.flush()
        assert holder.wait(timeout=10) == 0
    assert _run(root, NAME)[0] == 0


def test_keep_home_then_full_retire(root):
    home = _profile(root)
    from hermes_state import SessionDB
    SessionDB(db_path=home / "state.db").close()  # a served profile has its own store
    result = profile_retire.retire_shared_profile(root, NAME, keep_home=True)
    assert (result.host, result.identity, result.home_removed) == ("absent", "local", False)
    assert home.is_dir() and (root / "profiles" / ".deleted" / NAME).is_file()
    assert profile_retire.retire_shared_profile(root, NAME).home_removed is True
    assert not home.exists()


def test_held_gateway_lock_exits_3_and_keeps_the_home_until_released(root):
    home = _profile(root)
    holder = subprocess.Popen([sys.executable, "-c", _HOLDER, str(home)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True, cwd=str(REPO))
    try:
        assert holder.stdout.readline().strip() == "held"
        code, out, err = _run(root, "--owner-timeout", "1", NAME)
        assert code == 3 and out == "" and "gateway.lock" in err
        assert home.is_dir() and (root / "profiles" / ".deleted" / NAME).is_file()
    finally:
        holder.stdin.write("\n")
        holder.stdin.flush()
        assert holder.wait(timeout=10) == 0
    assert _run(root, NAME)[0] == 0
    assert not home.exists()


def _answer_host(monkeypatch, unserve_answers, purge_answer):
    from gateway import control_socket
    answers = iter(unserve_answers)
    calls = []
    monkeypatch.setattr(control_socket, "request_unserve_profile", lambda _root, name: next(answers))
    monkeypatch.setattr(control_socket, "purge_gateway_profile_identity",
                        lambda _root, name: calls.append(name) or purge_answer)
    monkeypatch.setattr(control_socket, "identify_gateway", lambda _root: {"pid": 1})
    monkeypatch.setattr(profile_retire, "_PENDING_RETRY_SECONDS", 0.0)
    return calls


def test_live_host_unserves_after_pending_and_purges_through_its_verb(root, monkeypatch):
    _profile(root)
    not_served = {"error": f"profile '{NAME}' is not served"}
    calls = _answer_host(monkeypatch, [{"pending": True}, not_served], {"ok": True, "dropped": 2})
    result = profile_retire.retire_shared_profile(root, NAME)
    assert (result.host, result.identity, result.home_removed) == ("unserved", "purged", True)
    assert calls == [NAME]


@pytest.mark.parametrize(("unserve", "purge"), [
    ([{"error": "host multiplexer is not ready"}], {"ok": True}),
    ([None], {"ok": True}),  # the host is up (identify answers) but unserve got no answer
    ([{"unserved": NAME}], None),
    ([{"unserved": NAME}], {"ok": False, "error": "boom"}),
], ids=["unserve-error", "unserve-silent", "purge-silent", "purge-error"])
def test_host_failure_is_4_with_tombstone_kept_and_home_untouched(root, monkeypatch, unserve, purge):
    home = _profile(root)
    _answer_host(monkeypatch, unserve, purge)
    with pytest.raises(profile_retire.HostRefused) as exc:
        profile_retire.retire_shared_profile(root, NAME)
    assert exc.value.exit_code == 4
    assert home.is_dir() and (root / "profiles" / ".deleted" / NAME).is_file()


def test_pending_past_owner_timeout_is_4(root, monkeypatch):
    _profile(root)
    _answer_host(monkeypatch, iter(lambda: {"pending": True}, None), {"ok": True})
    with pytest.raises(profile_retire.HostRefused, match="pending"):
        profile_retire.retire_shared_profile(root, NAME, owner_timeout=0.2)


def test_root_other_than_hermes_home_is_refused(root, tmp_path):
    other = tmp_path / "other"
    (other / "profiles").mkdir(parents=True)
    with pytest.raises(profile_retire.UnsafeRetire):
        profile_retire.retire_shared_profile(other, NAME)
    assert not (other / "profiles" / ".deleted").exists()
