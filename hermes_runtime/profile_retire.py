"""Retire one profile of the shared multiplexed host from another Pod (AGE-21).

``hermes profile delete`` cannot do this from a provisioning Job: it finds the live host through PID
checks (``gateway.status.live_gateway_pid_for_home``) that fail across PID namespaces, so it skips
the unserve and purges identity behind the back of the host's in-memory routing index, and it
refuses a profile whose directory is already gone. This module runs the same sequence as
``hermes_cli.profiles.delete_profile`` — tombstone, unserve, purge identity, wait for
``gateway.lock``, rmtree — but reaches the host through its control socket in the shared root,
and reports a machine-readable outcome.

CLI: ``python -m hermes_runtime.profile_retire --root /root/.hermes [--keep-home]
[--owner-timeout 60] env_<32 hex>``. Exit codes: 0 done, 2 bad arguments or unsafe path (nothing
done), 3 ``gateway.lock`` still held after ``--owner-timeout``, 4 the host failed or timed out on
unserve/purge, 1 anything else. On success the last stdout line is the ``RetireResult`` JSON.
Repeating after any code but 2 is safe. The tombstone is never removed.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Literal

PROFILE_NAME_RE = re.compile(r"^env_[a-f0-9]{32}$")
_PENDING_RETRY_SECONDS = 0.5

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_UNSAFE = 2
EXIT_OWNER_HELD = 3
EXIT_HOST = 4


class RetireError(RuntimeError):
    exit_code = EXIT_FAILED


class UnsafeRetire(RetireError):
    exit_code = EXIT_UNSAFE


class OwnerStillHolds(RetireError):
    exit_code = EXIT_OWNER_HELD


class HostRefused(RetireError):
    exit_code = EXIT_HOST


@dataclass(frozen=True)
class RetireResult:
    profile: str
    tombstoned: bool
    host: Literal["unserved", "not_served", "absent"]
    identity: Literal["purged", "local"]
    # The profile directory does not exist when the call returns.
    home_removed: bool


def retire_shared_profile(root: Path, name: str, *, keep_home: bool = False,
                          owner_timeout: float = 60.0) -> RetireResult:
    """Take ``root/profiles/name`` out of the shared host for good; see the module docstring."""
    home = _checked_home(Path(root), name)
    from hermes_constants import mark_named_profile_deleted
    mark_named_profile_deleted(home)
    deadline = time.monotonic() + owner_timeout
    host = _unserve(root, name, deadline)
    if host != "absent":
        _purge_on_host(root, name)
    if host == "absent":
        # The host's stores are rewritten here only while its own gateway.lock is ours: a host that
        # is up but silent on the socket keeps that lock, and none can start mid-purge.
        from gateway.runtime_ownership import OwnershipConflict, exclusive_maintenance
        try:
            with exclusive_maintenance([Path(root)]):
                _wait_unowned(home, name, deadline, owner_timeout)
                _purge_identity_offline(Path(root), name)
        except OwnershipConflict as exc:
            raise HostRefused("the host holds gateway.lock of the root but did not answer") from exc
    else:
        _wait_unowned(home, name, deadline, owner_timeout)
    if not keep_home and home.exists():
        from hermes_cli.profiles_remove import _rmtree_make_writable, _rmtree_with_retry
        _rmtree_with_retry(home, _rmtree_make_writable)
    return RetireResult(profile=name, tombstoned=True, host=host,
                        identity="local" if host == "absent" else "purged",
                        home_removed=not home.exists())


def _checked_home(root: Path, name: str) -> Path:
    if not PROFILE_NAME_RE.fullmatch(name):
        raise UnsafeRetire("profile name must match env_<32 hex>")
    from hermes_constants import get_default_hermes_root
    if root.resolve() != get_default_hermes_root().resolve():
        # The identity purge and the profile primitives resolve this process's Hermes root.
        raise UnsafeRetire(f"--root {root} is not this process's Hermes root (HERMES_HOME)")
    profiles = root / "profiles"
    if profiles.is_symlink() or not profiles.is_dir():
        raise UnsafeRetire(f"{profiles} must be a real directory")
    home = profiles / name
    from hermes_constants import profile_tombstone_path
    tombstone = profile_tombstone_path(home)
    for path in (home, tombstone.parent, tombstone):
        if path.is_symlink():
            raise UnsafeRetire(f"{path} is a symlink")
    if tombstone.parent.exists() and not tombstone.parent.is_dir():
        raise UnsafeRetire(f"{tombstone.parent} must be a directory")
    return home


def _unserve(root: Path, name: str, deadline: float) -> Literal["unserved", "not_served", "absent"]:
    """Ask the host to stop serving ``name``; ``pending`` (teardown still running) is retried."""
    from gateway.control_socket import identify_gateway, request_unserve_profile
    pending_seen = False
    while True:
        answer = request_unserve_profile(root, name)
        if answer is None:
            if identify_gateway(root) is not None:
                raise HostRefused("the host is up but did not answer unserve-profile")
            if pending_seen:
                raise HostRefused("the host went away while unserving")
            return "absent"
        if answer.get("unserved") == name:
            return "unserved"
        if answer.get("error") == f"profile '{name}' is not served":
            # After ``pending`` the teardown we started finished; otherwise it was never served here.
            return "unserved" if pending_seen else "not_served"
        if answer.get("pending") is not True:
            raise HostRefused(f"unserve-profile failed: {answer.get('error') or answer!r}")
        pending_seen = True
        if time.monotonic() >= deadline:
            raise HostRefused("unserve-profile still pending at --owner-timeout")
        time.sleep(_PENDING_RETRY_SECONDS)


def _purge_on_host(root: Path, name: str) -> None:
    from gateway.control_socket import purge_gateway_profile_identity
    answer = purge_gateway_profile_identity(root, name)
    if not (isinstance(answer, dict) and answer.get("ok") is True):
        reason = answer.get("error") if isinstance(answer, dict) else "no answer"
        raise HostRefused(f"purge-profile-identity failed: {reason}")


def _wait_unowned(home: Path, name: str, deadline: float, owner_timeout: float) -> None:
    if home.is_dir():
        from hermes_cli.profiles_remove import wait_profile_unowned
        if not wait_profile_unowned(home, timeout=max(0.0, deadline - time.monotonic())):
            raise OwnerStillHolds(f"gateway.lock of {name} is still held after {owner_timeout:g}s")


def _purge_identity_offline(root: Path, name: str) -> None:
    """What the ``purge-profile-identity`` verb does on a live host, done on its durable stores,
    touching only ``agent:<name>:*`` and the rows naming the profile.

    ``SessionDB.purge_profile_state`` on the host's ``state.db`` (routing rows by key prefix,
    heartbeats, delivery obligations, topic bindings) — the primitive ``purge_profile_identity``
    uses offline. That function is not called itself: it also opens ``profiles/<name>/state.db``,
    which the store guard refuses under a tombstone; that database leaves with the home.
    The routing index's legacy mirror ``sessions/sessions.json`` is filtered as raw JSON: the next
    host start imports keys the database lacks, so a key left there comes back. Every other entry
    is kept byte-for-byte as data, whatever platform it names. Caller holds the root's gateway.lock.
    """
    db_path = root / "state.db"
    if db_path.exists():
        from hermes_state_registry import acquire, release_or_close
        db = acquire(db_path)
        try:
            db.purge_profile_state(name)
        finally:
            release_or_close(db)
    mirror = root / "sessions" / "sessions.json"
    if not mirror.is_file():
        return
    entries = json.loads(mirror.read_text(encoding="utf-8-sig"))
    prefix = f"agent:{name}:"
    kept = {key: value for key, value in entries.items() if not key.startswith(prefix)}
    if len(kept) != len(entries):
        from utils import atomic_json_write
        atomic_json_write(mirror, kept, mode=0o600)  # as the host writes its mirror


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m hermes_runtime.profile_retire",
                                     description="Retire a profile of the shared Hermes host.")
    parser.add_argument("--root", required=True, type=Path, help="shared Hermes root (HERMES_HOME of the host)")
    parser.add_argument("--keep-home", action="store_true", help="stop before removing the profile directory")
    parser.add_argument("--owner-timeout", type=float, default=60.0,
                        help="seconds to wait for the host to release the profile")
    parser.add_argument("name", help="profile name, env_<32 hex>")
    args = parser.parse_args(argv)
    if not args.owner_timeout >= 0:
        parser.error("--owner-timeout must be >= 0")
    return args


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parse(argv)
    except SystemExit as exc:
        return EXIT_OK if exc.code == 0 else EXIT_UNSAFE
    # Bind before importing Hermes: its roots resolve from HERMES_HOME (memoised on first use).
    os.environ["HERMES_HOME"] = str(args.root)
    try:
        result = retire_shared_profile(args.root, args.name, keep_home=args.keep_home,
                                       owner_timeout=args.owner_timeout)
    except RetireError as exc:
        print(f"profile_retire: {exc}", file=sys.stderr)
        return exc.exit_code
    except Exception as exc:  # health: allow BLE001 -- CLI boundary: any other failure is exit 1 (retryable)
        print(f"profile_retire: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_FAILED
    print(json.dumps(asdict(result), sort_keys=True), flush=True)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
