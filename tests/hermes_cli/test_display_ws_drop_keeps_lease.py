"""A dropped link retains control only during its reconnect grace; a clean close releases now.
Bounded drop expiry and active-viewer renewal are covered by test_display_lease_liveness.py."""

from __future__ import annotations

import asyncio
import os
import tempfile

import pytest

from hermes_cli.web_routers import display
from tools.bot_desktop import lease


class _Ws:
    """Just enough of a Starlette WebSocket: one disconnect message with the given close code."""

    def __init__(self, close_code: int):
        self._code = close_code
        self.closed = False

    async def accept(self):
        pass

    async def receive(self):
        await asyncio.sleep(0.05)
        return {"type": "websocket.disconnect", "code": self._code}

    async def send_bytes(self, data):
        pass

    async def close(self, code=1000, reason=""):
        self.closed = True


async def _bridge_once(close_code: int, home: str) -> lease.Lease:
    sock_dir = os.path.join(home, "bot-desktop")
    os.makedirs(sock_dir, exist_ok=True)
    sock = os.path.join(sock_dir, "rfb.sock")

    async def _xvnc(reader, writer):  # a silent framebuffer
        await asyncio.sleep(1)
        writer.close()

    server = await asyncio.start_unix_server(_xvnc, path=sock)
    try:
        info = {"hermes_home": home, "viewer_id": "desk-1"}
        await display._bridge(_Ws(close_code), info)
    finally:
        server.close()
    return lease.get(profile_key=home)


# 1005 (no status code) is what noVNC's code-less socket.close() AND some proxies produce on a drop, so
# the server keeps the lease for a short reconnect grace; Desktop intentional close sends1000.
@pytest.mark.parametrize(("close_code", "human_keeps_control"), [(1006, True), (1005, True), (1000, False)])
def test_only_a_clean_viewer_close_hands_the_screen_back(monkeypatch, close_code, human_keeps_control):
    lease._reset_for_tests()
    with tempfile.TemporaryDirectory() as home:
        lease.acquire("desk-1", profile_key=home)
        after = asyncio.run(_bridge_once(close_code, home))
    lease._reset_for_tests()
    assert (after.holder == lease.HUMAN) is human_keeps_control, after


def test_ex_holder_who_handed_back_is_not_evicted_by_a_later_takeover():
    """desk-1 holds, hands back to the agent, then desk-2 takes over: desk-1 is a plain watcher again
    and must stay connected; only a takeover WHILE desk-1 held (or believed it held) kicks it."""
    held = {"ever": False}
    assert display._should_evict(held, lease.Lease(holder=lease.HUMAN, viewer_id="desk-1"), "desk-1") is False
    assert display._should_evict(held, lease.Lease(holder=lease.AGENT), "desk-1") is False
    assert display._should_evict(held, lease.Lease(holder=lease.HUMAN, viewer_id="desk-2"), "desk-1") is False

    held = {"ever": False}
    display._should_evict(held, lease.Lease(holder=lease.HUMAN, viewer_id="desk-1"), "desk-1")
    assert display._should_evict(held, lease.Lease(holder=lease.HUMAN, viewer_id="desk-2"), "desk-1") is True


class _OpenWs(_Ws):
    """Stays open until ``finish`` is set, then reports a clean close."""

    def __init__(self):
        super().__init__(1000)
        self.finish = asyncio.Event()

    async def receive(self):
        await self.finish.wait()
        return {"type": "websocket.disconnect", "code": self._code}


def test_a_takeover_made_by_another_process_stops_input_before_the_next_frame(monkeypatch):
    """The authoritative frame gate also observes a transition made by another process."""
    captured = {}

    class _Filter(display._DesktopInputFilter):
        def __init__(self, allow_input, **kwargs):
            super().__init__(allow_input, **kwargs)
            captured["allow"] = allow_input
            captured["ready"].set()
    monkeypatch.setattr(display, "_DesktopInputFilter", _Filter)

    async def _run(home: str) -> None:
        sock_dir = os.path.join(home, "bot-desktop")
        os.makedirs(sock_dir, exist_ok=True)
        async def _xvnc(reader, writer):
            # Keep the synthetic RFB endpoint alive until the bridge closes its writer.
            await reader.read()
            writer.close()

        server = await asyncio.start_unix_server(_xvnc, path=os.path.join(sock_dir, "rfb.sock"))
        captured["ready"] = asyncio.Event()
        ws = _OpenWs()
        task = asyncio.create_task(display._bridge(ws, {"hermes_home": home, "viewer_id": "desk-1"}))
        try:
            await asyncio.wait_for(captured["ready"].wait(), 2)
            assert captured["allow"]() is True
            # Another process takes over: the file changes, no listener in this process is told.
            lease._write(lease._path(home), lease.Lease(holder=lease.HUMAN, viewer_id="desk-2", epoch=2))
            assert captured["allow"]() is False
        finally:
            ws.finish.set()
            await task
            server.close()

    lease._reset_for_tests()
    with tempfile.TemporaryDirectory() as home:
        lease.acquire("desk-1", profile_key=home)
        asyncio.run(_run(home))
    lease._reset_for_tests()


def test_no_bridge_task_or_socket_outlives_the_bridge():
    """The pumps were cancelled but never awaited and the Xvnc writer closed without wait_closed, so
    a returned _bridge still had tasks (and a half-closed socket) in flight on the loop; a viewer
    reconnecting in a tight loop accumulated them. Everything the bridge started is finished, and
    Xvnc has seen EOF, when it returns."""
    async def _run(home: str) -> set:
        sock_dir = os.path.join(home, "bot-desktop")
        os.makedirs(sock_dir, exist_ok=True)
        xvnc_saw_eof = asyncio.Event()

        async def _xvnc(reader, writer):
            await reader.read()  # until the bridge closes its end
            xvnc_saw_eof.set()

        server = await asyncio.start_unix_server(_xvnc, path=os.path.join(sock_dir, "rfb.sock"))
        try:
            await display._bridge(_Ws(1000), {"hermes_home": home, "viewer_id": "desk-1"})
            leftover = {t for t in asyncio.all_tasks()
                        if not t.done() and t.get_coro().__qualname__.startswith("_bridge.")}
            await asyncio.wait_for(xvnc_saw_eof.wait(), 2)
            return leftover
        finally:
            server.close()

    lease._reset_for_tests()
    with tempfile.TemporaryDirectory() as home:
        leftover = asyncio.run(_run(home))
    assert leftover == set(), [t.get_coro() for t in leftover]


@pytest.fixture
def managed_bridge(monkeypatch, tmp_path):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from tools.bot_desktop import runtime

    handshake = b"RFB 003.008\n\x01\x01"
    update = b"\x03" + b"\0" * 9
    paste = b"\x06\0\0\0\0\0\0\x03abc"
    other_update = b"\x03\x01" + b"\0" * 8
    lease.acquire("viewer", profile_key=str(tmp_path))
    written, activity = [], []
    hooks = SimpleNamespace(before_pin=lambda: None)

    class Ws(_Ws):
        def __init__(self):
            super().__init__(1000)
            self.messages = iter((handshake + update + paste + other_update,))

        async def receive(self):
            chunk = next(self.messages, None)
            if chunk is not None:
                return {"type": "websocket.receive", "bytes": chunk}
            return await super().receive()

    class Writer:
        def write(self, frame):
            written.append(frame)

        async def drain(self):
            pass

        def close(self):
            pass

        async def wait_closed(self):
            pass

    writer = Writer()

    async def open_rfb(*_, **_kw):
        return asyncio.StreamReader(), writer, None

    @contextmanager
    def pin(uid, container_id):
        hooks.before_pin()
        yield {"uid": uid, "container_id": container_id}, 0

    monkeypatch.setattr(display, "_open_rfb", open_rfb)
    lifecycle = SimpleNamespace(pin_live_stream=pin, _finish=lambda _: None,
                                record_activity=lambda *_: activity.append(True) or True)
    monkeypatch.setattr(runtime, "managed_sandbox_lifecycle", lambda: lifecycle)
    monkeypatch.setattr(display, "_desktop_viewer_idle_seconds", lambda _: 0)
    monkeypatch.setattr(lease, "renew", lambda *_a, **_k: True)

    async def bridge():
        await display._bridge(Ws(), {"hermes_home": str(tmp_path), "viewer_id": "viewer",
                                     "sandbox_generation": "u0|c0"})

    return SimpleNamespace(bridge=bridge, hooks=hooks, written=written, activity=activity,
                           head=handshake + update, paste=paste, end=other_update, home=str(tmp_path))


@pytest.mark.asyncio
@pytest.mark.parametrize("hand_back", [False, True])
async def test_mixed_rfb_chunk_delivers_service_frames_even_when_lease_epoch_changes(managed_bridge, hand_back):
    fixture = managed_bridge
    if hand_back:
        fixture.hooks.before_pin = lambda: lease.release("viewer", profile_key=fixture.home)
    await asyncio.wait_for(fixture.bridge(), 2)
    assert b"".join(fixture.written) == fixture.head + (b"" if hand_back else fixture.paste) + fixture.end
    assert fixture.activity == ([] if hand_back else [True])


@pytest.mark.asyncio
@pytest.mark.platforms("posix")
async def test_rfb_lease_flock_does_not_stall_the_event_loop(managed_bridge, monkeypatch):
    from threading import Event, Thread

    fixture = managed_bridge
    waiting = asyncio.Event()
    loop = asyncio.get_running_loop()
    actual_lock = lease._locked
    held, release, unlocked = Event(), Event(), Event()

    def hold_grant():
        with actual_lock(lease._path(fixture.home)):
            held.set()
            release.wait(3)
        unlocked.set()

    holder = Thread(target=hold_grant, daemon=True)
    holder.start()
    assert await asyncio.to_thread(held.wait, 2)

    class ObservedLock(actual_lock):
        def __enter__(self):
            loop.call_soon_threadsafe(waiting.set)
            return super().__enter__()

    monkeypatch.setattr(lease, "_locked", ObservedLock)
    bridge = asyncio.create_task(fixture.bridge())
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        assert not unlocked.is_set()
        assert fixture.written == [fixture.head]
        assert fixture.activity == []
    finally:
        release.set()
        await asyncio.wait_for(bridge, 2)
        holder.join(1)
    assert fixture.written == [fixture.head, fixture.paste, fixture.end]
    assert fixture.activity == [True]


@pytest.mark.asyncio
@pytest.mark.platforms("posix")
async def test_rfb_unlock_does_not_queue_behind_heartbeat(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from tests.waiting import wait_until

    loop = asyncio.get_running_loop()
    real_offload = asyncio.to_thread
    pool = ThreadPoolExecutor(max_workers=1)
    path = lease._path(str(tmp_path))
    grant = lease.acquire("holder", profile_key=str(tmp_path))
    real_lock = lease._locked
    heartbeats = []

    def heartbeat():
        def lease_available():
            try:
                with real_lock(path, blocking=False):
                    return lease._read(path).epoch == grant.epoch
            except BlockingIOError:
                return False

        # A deadline in the contender lets even the broken bridge unwind.
        return wait_until(lease_available, timeout=2, what="RFB lease released for renewal")

    async def offload(fn, *args, **kwargs):
        return await loop.run_in_executor(pool, lambda: fn(*args, **kwargs))

    class Writer:
        def write(self, data):
            assert data == b"input"
            heartbeats.append(loop.run_in_executor(pool, heartbeat))

    try:
        monkeypatch.setattr(asyncio, "to_thread", offload)
        assert await display._write_authorized_input(Writer(), b"input", path, lambda _: True)
        assert await heartbeats[0]
    finally:
        monkeypatch.setattr(asyncio, "to_thread", real_offload)
        await real_offload(pool.shutdown)


@pytest.mark.asyncio
async def test_cancel_during_initial_lease_read_closes_rfb_and_forgets_stream(tmp_path, monkeypatch):
    from threading import Event
    from types import SimpleNamespace

    from hermes_constants import hermes_home_key

    key = (hermes_home_key(str(tmp_path)), "opening")
    entered, unblock = asyncio.Event(), Event()
    loop = asyncio.get_running_loop()
    closed = []

    async def wait_closed():
        closed.append("writer waited")

    async def open_rfb(*_, **_kw):
        return asyncio.StreamReader(), SimpleNamespace(
            close=lambda: closed.append("writer closed"), wait_closed=wait_closed,
        ), SimpleNamespace(kill=lambda: closed.append("relay killed"))

    def get_lease(_):
        loop.call_soon_threadsafe(entered.set)
        unblock.wait(2)
        return lease.Lease()

    monkeypatch.setattr(display, "_open_rfb", open_rfb)
    monkeypatch.setattr(lease, "get", get_lease)
    task = asyncio.create_task(display._bridge(_Ws(1006), {
        "hermes_home": str(tmp_path), "viewer_id": key[1],
    }))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert display._viewer_streams[key].active
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert set(closed) == {"writer closed", "writer waited", "relay killed"}
        assert key not in display._viewer_streams
    finally:
        unblock.set()
        display._viewer_streams.pop(key, None)


@pytest.fixture
def spawn_rfb_relay():
    import subprocess
    import sys

    relays = []

    def spawn():
        relay = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        relays.append(relay)
        return relay

    try:
        yield spawn
    finally:
        for relay in relays:
            relay.kill()
            relay.wait(timeout=5)
            relay.stdin.close()
            relay.stdout.close()


@pytest.mark.asyncio
@pytest.mark.platforms("posix")
@pytest.mark.parametrize("browser_window", [False, True], ids=["desktop", "browser-window"])
async def test_cancel_while_rfb_open_worker_owns_a_relay(spawn_rfb_relay, tmp_path, monkeypatch, browser_window):
    from threading import Event

    from hermes_constants import hermes_home_key
    from tests.waiting import async_wait_until
    from tools.bot_desktop import browser_window as browser_runtime, runtime

    loop = asyncio.get_running_loop()
    opened, unblock = asyncio.Event(), Event()
    stream_key = (hermes_home_key(str(tmp_path)), "opening-worker")
    relays = []

    def open_stream(**kwargs):
        relay = spawn_rfb_relay()
        relays.append(relay)
        loop.call_soon_threadsafe(opened.set)
        assert unblock.wait(5)
        return relay

    info = {
        "hermes_home": str(tmp_path), "viewer_id": stream_key[1], "sandbox_generation": "uid|container",
    }
    if browser_window:
        info.update(surface="browser-window", lease_epoch=1, window_nonce="fixture")
        monkeypatch.setattr(runtime, "screen_generation", lambda: info["sandbox_generation"])
        monkeypatch.setattr(browser_runtime, "open_stream", lambda *_: (open_stream(), {}))
    else:
        monkeypatch.setattr(runtime, "open_rfb_stream", open_stream)
    bridge = asyncio.create_task(display._bridge(_Ws(1006), info))
    try:
        await asyncio.wait_for(opened.wait(), 10)
        bridge.cancel()
        with pytest.raises(asyncio.CancelledError):
            await bridge
        assert stream_key not in display._viewer_streams
    finally:
        unblock.set()
    relay, = relays
    await async_wait_until(
        lambda: relay.poll() is not None and relay.stdin.closed and relay.stdout.closed,
        timeout=3, what="cancelled relay exited and closed its pipes",
    )


@pytest.mark.asyncio
@pytest.mark.platforms("posix")
async def test_cancel_during_relay_io_closes_partially_connected_pipes(spawn_rfb_relay, monkeypatch):
    from tests.waiting import async_wait_until

    loop = asyncio.get_running_loop()
    live_rfb_relay = spawn_rfb_relay()
    connecting = asyncio.Event()
    read_pipe, write_pipe = loop.connect_read_pipe, loop.connect_write_pipe
    transports = []

    async def collect_read(*args):
        result = await read_pipe(*args)
        transports.append(result[0])
        return result

    async def pause_write(*args):
        result = await write_pipe(*args)
        transports.append(result[0])
        connecting.set()
        await asyncio.Future()

    monkeypatch.setattr(loop, "connect_read_pipe", collect_read)
    monkeypatch.setattr(loop, "connect_write_pipe", pause_write)
    opening = asyncio.create_task(display._relay_io(live_rfb_relay))
    try:
        await asyncio.wait_for(connecting.wait(), 5)
        opening.cancel()
        with pytest.raises(asyncio.CancelledError):
            await opening
        assert len(transports) == 2 and all(transport.is_closing() for transport in transports)
        await async_wait_until(lambda: live_rfb_relay.poll() is not None, timeout=2, what="partial relay exited")
        assert live_rfb_relay.stdin.closed and live_rfb_relay.stdout.closed
    finally:
        for transport in transports:
            transport.close()


@pytest.mark.asyncio
@pytest.mark.platforms("posix")
async def test_rejected_browser_handshake_releases_selector_fd_for_next_pipe(tmp_path, monkeypatch):
    import selectors
    import subprocess
    import sys

    from tools.bot_desktop import browser_window

    loop = asyncio.get_running_loop()
    selector = loop._selector
    assert isinstance(selector, selectors.BaseSelector)

    relay = await asyncio.to_thread(
        subprocess.Popen,
        [sys.executable, "-u", "-c", "import sys; print('invalid JSON'); sys.stdin.buffer.read()"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    )
    previous_fd = relay.stdout.fileno()
    monkeypatch.setattr(browser_window, "open_stream", lambda *_: (relay, {}))

    async def finish_view(*_args, **_kwargs):
        pass

    monkeypatch.setattr(display, "_finish_browser_view", finish_view)
    closes = []

    class RejectedViewer(_Ws):
        async def close(self, code=1000, reason=""):
            closes.append((code, reason))

    replacement_transport = None
    try:
        await asyncio.wait_for(display._bridge(RejectedViewer(1006), {
            "hermes_home": str(tmp_path), "viewer_id": "bad-handshake",
            "surface": "browser-window", "lease_epoch": 1, "window_nonce": "fixture",
        }), 10)
        assert closes == [(display._CLOSE_DESKTOP_GONE, "browser-window-unavailable")]
        assert previous_fd not in selector.get_map()
        assert relay.stdin.closed and relay.stdout.closed
        read_fd, write_fd = os.pipe()
        if write_fd == previous_fd:
            new_write = os.dup(write_fd)
            os.close(write_fd)
            write_fd = new_write
        if read_fd != previous_fd:
            os.dup2(read_fd, previous_fd)
            os.close(read_fd)
        with os.fdopen(previous_fd, "rb", buffering=0) as fresh_read, os.fdopen(write_fd, "wb", buffering=0) as fresh_write:
            reader = asyncio.StreamReader()
            replacement_transport, _ = await loop.connect_read_pipe(
                lambda: asyncio.StreamReaderProtocol(reader), fresh_read)
            try:
                fresh_write.write(b"next pipe\n")
                assert await asyncio.wait_for(reader.readline(), 2) == b"next pipe\n"
            finally:
                replacement_transport.close()
            assert await asyncio.wait_for(reader.read(), 2) == b""
    finally:
        if replacement_transport is not None:
            replacement_transport.close()
        if relay.poll() is None:
            relay.kill()
        await asyncio.to_thread(relay.wait, timeout=5)
        relay.stdin.close()
        relay.stdout.close()
