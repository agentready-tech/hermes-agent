"""Live profile pins shared by a turn and its actual tool workers."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar, copy_context
import logging
import os
from threading import Lock

from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)
_scopes = ContextVar("sandbox_pin_scopes", default=())
_pin_releases = ThreadPoolExecutor(thread_name_prefix="sandbox-pin-release")


class SandboxPinScope:
    def __init__(self):
        self.home = get_hermes_home().resolve()
        self.lock = Lock()
        self.pins = {}
        self.closed = False

    def retain(self, lifecycle, identity, fd):
        if self.home != lifecycle.home.resolve():
            return
        key = (lifecycle.workload, identity["uid"], identity["container_id"])
        with self.lock:
            if not self.closed and key not in self.pins:
                self.pins[key] = (lifecycle, identity, os.dup(fd))

    def close(self):
        with self.lock:
            self.closed = True
            pins, self.pins = self.pins, {}
        for lifecycle, identity, fd in pins.values():
            try:
                lifecycle._finish(identity)
            except (OSError, RuntimeError):
                logger.warning("Could not record Kubernetes sandbox pin release (%s)", lifecycle.namespace)
            finally:
                os.close(fd)


@contextmanager
def sandbox_pin_scope(*, independent=False):
    scope = SandboxPinScope()
    token = _scopes.set((scope,) if independent else (*_scopes.get(), scope))
    try:
        yield
    finally:
        _scopes.reset(token)
        scope.close()


def retain_for_turn(lifecycle, identity, fd):
    for scope in _scopes.get():
        scope.retain(lifecycle, identity, fd)


async def run_pin_cleanup(fn, *args):
    """Complete pin bookkeeping independently of workers blocked on admission."""
    context = copy_context()
    return await asyncio.get_running_loop().run_in_executor(_pin_releases, context.run, fn, *args)


@asynccontextmanager
async def async_pin(manager, *, release_inline=False):
    """Run admission off-loop. Inline exit is for managers that only unlock or close."""
    context = copy_context()
    entry = asyncio.create_task(asyncio.to_thread(context.run, manager.__enter__))
    try:
        value = await asyncio.shield(entry)
        yield value
    finally:
        # Admission itself cannot be interrupted once in a worker. Even a cancelled
        # request owns the eventual exit if admission succeeds.
        async def release():
            await asyncio.wait({entry})
            if not entry.cancelled() and entry.exception() is None:
                if release_inline:
                    context.run(manager.__exit__, None, None, None)
                else:
                    await run_pin_cleanup(context.run, manager.__exit__, None, None, None)

        await asyncio.shield(asyncio.create_task(release()))
