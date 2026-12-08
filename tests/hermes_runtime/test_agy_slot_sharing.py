"""Regression for AGE-17: a Gemini subagent must not fail while its parent's ACP session holds the slot.

Model requests share a credential slot; login and prepare own it and report ``busy``, never
``transport``. Clear revokes at once and leaves the files to a later authority sweep while a
request still holds the slot. Slot workers run the real ``agy_slot.operate`` in their own processes
(``agy_slot_fixture.py``) through the real ``LocalAuthority`` launch and control paths.
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from importlib import import_module
import errno
import fcntl
import os
from pathlib import Path
import subprocess
import sys

import pytest

from hermes_runtime.standalone import agy_keyring, agy_local_authority
from hermes_runtime.standalone.agy_local_authority import LocalAuthority
from hermes_runtime.standalone.agy_runtime import LOGIN_COMMAND
from providers.agy_policy import AgyError, BUSY_EXIT
from providers.agy_process import communicate
from tests.waiting import wait_until

pytestmark = pytest.mark.platforms("posix")

FIXTURE = Path(__file__).with_name("agy_slot_fixture.py")
PLUGIN = import_module("plugins.model-providers.gemini-antigravity")
PROTOCOL = import_module("plugins.model-providers.gemini-antigravity.protocol")


class Holder:
    """Keeps one slot operation running until released."""

    def __init__(self, directory):
        self.directory = directory
        self.released = False
        directory.mkdir()
        os.mkfifo(directory / "release")

    def marker(self):
        return f"HOLD<{self.directory}>"

    def wait(self):
        wait_until((self.directory / "held").exists, timeout=20, what="slot holder started")

    def release(self):
        self.released = True
        with open(self.directory / "release", "wb"):
            pass

    def abandon(self):
        """Teardown: free a holder a failed assertion left waiting, without blocking on a gone one."""
        if self.released:
            return
        try:
            os.close(os.open(self.directory / "release", os.O_WRONLY | os.O_NONBLOCK))
        except OSError as error:
            if error.errno != errno.ENXIO:
                raise


@pytest.fixture
def holder(tmp_path):
    made = []

    def make(name):
        made.append(Holder(tmp_path / name))
        return made[-1]

    yield make
    for each in made:
        each.abandon()


@pytest.fixture
def slot(tmp_path, monkeypatch, holder):
    storage = tmp_path / "store"
    home = tmp_path / "profiles" / ("env_" + "a" * 32)
    home.mkdir(parents=True)
    for name in ("a", "b"):
        (storage / home.name / name).mkdir(parents=True, mode=0o700)
        os.chown(storage / home.name / name, -1, os.getegid())  # BSD mkdir takes the parent's group
    (storage / home.name).chmod(0o700)
    storage.chmod(0o700)
    monkeypatch.setattr(agy_local_authority, "LOCAL_STORE", storage)
    monkeypatch.setattr(agy_local_authority, "SLOT_UID", os.geteuid())
    monkeypatch.setattr(agy_local_authority, "SLOT_GID", os.getegid())
    login_hold = holder("login-hold")
    monkeypatch.setattr(agy_local_authority, "command",
                        lambda *args: [sys.executable, "-I", str(FIXTURE), str(login_hold.directory), *map(str, args)])
    owner = LocalAuthority(home)
    stage = owner.stage(home)  # the real control path prepares the slot in a worker
    assert owner.promote(home, stage)
    return owner, {"slot": stage.slot, "generation": stage.generation}, login_hold


def request(owner, row, text):
    prompt, validators = PROTOCOL.prepare([{"role": "user", "content": text}], [], model="gemini-4-neon")
    turn = PLUGIN.AcpTurn(("fixture",), owner.spawn(owner.home, row["generation"], "inference", prompt))
    return turn, validators


def answer(turn, validators):
    try:
        return turn.receive(lambda: False, validators)["answer"]
    finally:
        turn.close()


def in_background(owner, row, text):
    """The request's own thread pumps its pipes, as the parent's turn thread does in production."""
    pool = ThreadPoolExecutor(1)
    future = pool.submit(lambda: answer(*request(owner, row, text)))
    pool.shutdown(wait=False)
    return future


def test_subagent_request_runs_while_parent_session_holds_the_slot(slot, holder):
    owner, row, _ = slot
    parent_hold = holder("parent")
    parent = in_background(owner, row, f"{parent_hold.marker()} ANSWER<PARENT_OK>")
    parent_hold.wait()

    assert answer(*request(owner, row, "ANSWER<SUBAGENT_OK>")) == "SUBAGENT_OK"

    parent_hold.release()
    assert parent.result(timeout=30) == "PARENT_OK"


def test_prepare_and_login_report_busy_while_a_request_runs(slot, holder):
    owner, row, _ = slot
    hold = holder("request")
    running = in_background(owner, row, f"{hold.marker()} ANSWER<DONE>")
    hold.wait()

    with pytest.raises(AgyError) as busy:
        owner.control(row["slot"], "prepare", row["generation"])
    assert busy.value.code == "busy"
    login = owner.launch(row, "login", LOGIN_COMMAND)
    with pytest.raises(AgyError) as busy:
        communicate(login, lambda _data: None, timeout=20, cancelled=lambda: False)
    assert busy.value.code == "busy"

    hold.release()
    assert running.result(timeout=30) == "DONE"
    assert owner.active(owner.home) == row["generation"]


def test_request_reports_busy_while_login_owns_the_slot(slot):
    owner, row, login_hold = slot
    login = owner.launch(row, "login", LOGIN_COMMAND)
    login.stdin.write(login.agy_request_frame)
    login.stdin.flush()
    login_hold.wait()

    with pytest.raises(AgyError) as busy:
        answer(*request(owner, row, "ANSWER<LATE>"))
    assert busy.value.code == "busy"

    login_hold.release()
    assert login.wait(timeout=20) == 0
    login.stdin.close()
    login.stdout.close()
    login.stderr.close()


def test_concurrent_first_launches_share_one_unlock_password(tmp_path, monkeypatch):
    """A second launch creating the password between our check and our create must not fail."""
    store = tmp_path / "store"
    store.mkdir()
    raw_open, raced = os.open, []

    def racing_open(path, flags, *args, **kwargs):
        if Path(path).parent == store and not raced:
            raced.append(None)
            raced[0] = agy_keyring.unlock_password(store)
        return raw_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(agy_keyring.os, "open", racing_open)
    password = agy_keyring.unlock_password(store)

    assert raced == [password] and len(password) >= 32
    assert [p.name for p in store.iterdir()] == ["unlock"]


def slot_files(owner, row):
    return agy_local_authority.LOCAL_STORE / owner.home.name / row["slot"]


@contextmanager
def exclusive(owner, row):
    """Hold the slot the way prepare or login does."""
    with open(slot_files(owner, row) / "worker.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def test_withdraw_beside_a_running_request_revokes_now_and_sweeps_after_it(slot, holder):
    owner, row, _ = slot
    files = slot_files(owner, row)
    hold = holder("request")
    running = in_background(owner, row, f"{hold.marker()} ANSWER<DONE>")
    hold.wait()

    owner.withdraw(owner.home, row["generation"], "containment")  # no busy from the held slot
    assert owner.active(owner.home) is None
    assert not (files / "generation").exists() and (files / "home").is_dir()
    prompt, validators = PROTOCOL.prepare([{"role": "user", "content": "ANSWER<LATE>"}], [], model="gemini-4-neon")
    late = owner.launch(row, "inference", prompt)
    with pytest.raises(AgyError):
        answer(PLUGIN.AcpTurn(("fixture",), late), validators)
    assert late.returncode == 125  # the worker refused the revoked generation
    with pytest.raises(AgyError, match="Connect"):
        owner.spawn(owner.home, row["generation"], "inference", prompt)
    assert (files / "home").is_dir()  # still held: the sweep waits

    hold.release()
    assert running.result(timeout=30) == "DONE"
    with pytest.raises(AgyError, match="Connect"):
        owner.spawn(owner.home, row["generation"], "inference", prompt)
    assert not (files / "home").exists()


def test_sweep_spares_a_marked_slot_and_a_slot_inside_prepare(slot):
    owner, row, _ = slot
    files = slot_files(owner, row)
    other = files.parent / ("b" if row["slot"] == "a" else "a")
    (other / "home").mkdir(mode=0o700)  # prepare's own window: home rebuilt, marker not yet written
    with exclusive(owner, {"slot": other.name}):
        assert answer(*request(owner, row, "ANSWER<SWEPT_NOTHING>")) == "SWEPT_NOTHING"
        assert (other / "home").is_dir() and (files / "home").is_dir()
    assert answer(*request(owner, row, "ANSWER<SWEPT>")) == "SWEPT"
    assert not (other / "home").exists() and (files / "generation").is_file() and (files / "home").is_dir()


def test_relogin_after_a_deferred_clear_keeps_the_fresh_store(slot, holder):
    owner, row, _ = slot
    hold = holder("request")
    running = in_background(owner, row, f"{hold.marker()} ANSWER<DONE>")
    hold.wait()
    owner.withdraw(owner.home, row["generation"], "auth_expired")
    hold.release()
    assert running.result(timeout=30) == "DONE"

    stage = owner.stage(owner.home)
    assert owner.promote(owner.home, stage)
    fresh = {"slot": stage.slot, "generation": stage.generation}
    assert answer(*request(owner, fresh, "ANSWER<FRESH>")) == "FRESH"
    files = slot_files(owner, fresh)
    assert (files / "generation").read_text() == stage.generation and (files / "home").is_dir()


def test_clear_racing_a_prepare_between_its_locks_keeps_the_new_store(tmp_path, monkeypatch):
    """flock's shared-to-exclusive upgrade is not atomic; a prepare can land in between."""
    from hermes_runtime.standalone import agy_slot

    marker, home = tmp_path / "generation", tmp_path / "home"
    home.mkdir()
    marker.write_text("a" * 32)
    raw_flock = fcntl.flock

    def prepare_between(lock, operation):
        if operation & fcntl.LOCK_EX:
            home.rmdir()
            home.mkdir()
            marker.write_text("b" * 32)
        return raw_flock(lock, operation)

    monkeypatch.setattr(fcntl, "flock", prepare_between)
    with open(tmp_path / "worker.lock", "a") as lock:
        assert agy_slot.clear(lock, marker, home, "a" * 32) == 0
    assert marker.read_text() == "b" * 32 and home.is_dir()


def test_models_report_busy_while_prepare_or_login_owns_the_slot(slot):
    owner, row, _ = slot
    with exclusive(owner, row), pytest.raises(AgyError) as busy:
        owner.models(owner.home, row["generation"])
    assert busy.value.code == "busy"


def test_cli_exit_75_during_login_is_a_failed_login_not_busy():
    from hermes_runtime.standalone.agy_slot import supervise_login

    child = subprocess.Popen([sys.executable, "-I", "-c", "raise SystemExit(75)"], stdin=subprocess.PIPE,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    incoming, writer = os.pipe()
    try:
        assert supervise_login(child, incoming, timeout=20) not in (0, BUSY_EXIT)
    finally:
        os.close(incoming)
        os.close(writer)


def test_disconnect_beside_a_running_request_finishes(slot, holder, monkeypatch):
    from hermes_runtime.standalone import agy_runtime
    from hermes_runtime.standalone.agy_selection import read_selection
    from hermes_runtime.standalone.panel_agy_login import GeminiSubscriptions
    from hermes_runtime.standalone.panel_subscriptions import Subscriptions
    from tests.hermes_runtime.test_panel_agy_login import VIEWER, Auth
    from tests.hermes_runtime.test_panel_agy_review2 import _managed_config, _read

    owner, row, _ = slot
    monkeypatch.setenv("HERMES_HOME", str(owner.home))
    monkeypatch.setattr(agy_runtime, "admit", lambda home, _operation: owner)
    service = Subscriptions(owner.home, Auth(), gemini=GeminiSubscriptions(owner.home))
    ticket = read_selection(owner.home, _managed_config(owner.home, generation=row["generation"]))
    agent = type("Agent", (), {"provider": "custom", "model": "managed-fixture", "session_id": "agentready_home",
                               "base_url": _read(owner.home)["model"]["base_url"]})()
    ticket.attach(agent)
    ticket.publish_applied(agent)
    hold = holder("request")
    running = in_background(owner, row, f"{hold.marker()} ANSWER<DONE>")
    hold.wait()

    result = asyncio.run(service.handle("subscriptions.disconnect", {"provider": "gemini"}, viewer=VIEWER))
    assert result == {"disconnected": True}
    assert "agy_selection" not in _read(owner.home)["autonomous"]["panel"]
    assert owner.active(owner.home) is None

    hold.release()
    assert running.result(timeout=30) == "DONE"


def test_panel_rpc_names_a_busy_slot(tmp_path, monkeypatch):
    import json
    import websockets.asyncio.client
    from hermes_runtime.standalone.panel_subscriptions import Subscriptions
    from tests.hermes_runtime.test_panel_agy_login import Auth

    sent = []

    class Remote:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        def __aiter__(self):
            async def rows():
                yield json.dumps({"id": 7, "method": "subscriptions.models", "params": {"provider": "gemini"}})
            return rows()

        async def send(self, data):
            sent.append(json.loads(data))

    async def busy(*_args, **_kwargs):
        raise AgyError("busy")

    monkeypatch.setattr(websockets.asyncio.client, "connect", lambda *_args, **_kwargs: Remote())
    service = Subscriptions(tmp_path, Auth())
    monkeypatch.setattr(service, "handle", busy)
    asyncio.run(service.bridge("wss://panel.fixture.invalid", "fixture-credential"))
    error, = (row["error"] for row in sent)
    assert error["data"] == {"reason": "busy"} and "занят" in error["message"]
