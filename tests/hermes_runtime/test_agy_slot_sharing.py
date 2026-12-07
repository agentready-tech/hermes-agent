"""Regression for AGE-17: a Gemini subagent must not fail while its parent's ACP session holds the slot.

Model requests share a credential slot; login, prepare and clear own it and report ``busy``,
never ``transport``. Slot workers run the real ``agy_slot.operate`` in their own processes
(``agy_slot_fixture.py``) through the real ``LocalAuthority`` launch and control paths.
"""

from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
import errno
import os
from pathlib import Path
import stat
import sys
from types import SimpleNamespace

import pytest

from hermes_runtime.standalone import agy_keyring, agy_local_authority
from hermes_runtime.standalone.agy_local_authority import LocalAuthority
from hermes_runtime.standalone.agy_runtime import LOGIN_COMMAND
from providers.agy_policy import AgyError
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
    (storage / home.name).chmod(0o700)
    storage.chmod(0o700)
    monkeypatch.setattr(agy_local_authority, "LOCAL_STORE", storage)
    monkeypatch.setattr(agy_local_authority, "SLOT_UID", os.geteuid())
    if os.getegid() != os.geteuid():
        def fixture_owner(fd, fstat=os.fstat):
            info = fstat(fd)
            if stat.S_ISDIR(info.st_mode):
                return SimpleNamespace(st_mode=info.st_mode, st_uid=info.st_uid, st_gid=info.st_uid)
            return info

        monkeypatch.setattr(agy_local_authority.os, "fstat", fixture_owner)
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


def test_store_changes_and_login_report_busy_while_a_request_runs(slot, holder):
    owner, row, _ = slot
    hold = holder("request")
    running = in_background(owner, row, f"{hold.marker()} ANSWER<DONE>")
    hold.wait()

    for action in ("prepare", "clear"):
        with pytest.raises(AgyError) as busy:
            owner.control(row["slot"], action, row["generation"])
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
