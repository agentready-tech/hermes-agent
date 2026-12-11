"""Bootstrap pinned CLI tools (claude, agy) into the persistent cli-tools volume."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tarfile
import time
from typing import Any, Callable
import urllib.error
import urllib.request
import zipfile

DEFAULT_ROOT = Path("/opt/agentsee-cli-tools")
DEFAULT_PROFILE_PATH = Path("/run/agentsee/worker-runtime-profile/profile.json")
PENDING_ACTIVATION_REL = Path("metadata") / "pending-activation.json"
CLI_TOOLS_INIT_BUDGET_SEC = 45.0
LOCK_TIMEOUT_SEC = 10.0
HTTP_CONNECT_TIMEOUT_SEC = 5.0
RETAIN_VERSIONS = 2

DEFAULT_BIN_NAMES: dict[str, str] = {
    "claudeCode": "claude",
    "agy": "agy",
}
SEARCH_BIN_CANDIDATES: dict[str, tuple[str, ...]] = {
    "agy": ("agy", "antigravity"),
    "claudeCode": ("claude",),
}
_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_CHUNK_BYTES = 65536


class InitTimeoutError(RuntimeError):
    reason = "init_timeout"


class ChecksumMismatchError(ValueError):
    reason = "checksum_mismatch"


class DownloadFailedError(RuntimeError):
    reason = "download_failed"


def _fsync_dir(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _atomic_write_json(path: Path, payload: Any, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_name = os.mkstemp(prefix=f".{path.name}.", dir=path.parent) if hasattr(os, "mkstemp") else (None, None)
    if fd is None:
        import tempfile
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, path)
        _fsync_dir(path.parent)
    finally:
        tmp_path.unlink(missing_ok=True)


def _atomic_symlink(target: str, link_path: Path) -> None:
    link_path.parent.mkdir(parents=True, exist_ok=True)
    if link_path.exists() and not link_path.is_symlink():
        if link_path.is_dir():
            shutil.rmtree(link_path)
        else:
            link_path.unlink()
    tmp_link = link_path.with_name(f".{link_path.name}.tmp.{os.getpid()}")
    tmp_link.unlink(missing_ok=True)
    try:
        os.symlink(target, tmp_link)
        os.replace(tmp_link, link_path)
        _fsync_dir(link_path.parent)
    finally:
        tmp_link.unlink(missing_ok=True)


def _remove_symlink(link_path: Path) -> None:
    if os.path.lexists(link_path):
        if link_path.is_symlink() or not link_path.is_dir():
            link_path.unlink()
        else:
            shutil.rmtree(link_path)
        _fsync_dir(link_path.parent)


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


@contextmanager
def acquire_install_lock(
    lock_path: Path,
    *,
    timeout_sec: float,
    clock: Callable[[], float] = time.monotonic,
):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if lock_path.is_symlink():
        raise DownloadFailedError(f"Unsafe lock path: {lock_path}")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    handle = os.fdopen(fd, "r+b")
    try:
        deadline = clock() + max(0.0, timeout_sec)
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if clock() >= deadline:
                    raise InitTimeoutError("Timed out waiting for cli-tools .install.lock") from None
                time.sleep(min(0.05, max(0.005, deadline - clock())))
        try:
            yield
        finally:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        handle.close()


def _check_deadline(deadline: float | None, clock: Callable[[], float], stage: str) -> float | None:
    if deadline is None:
        return None
    remaining = deadline - clock()
    if remaining <= 0:
        raise InitTimeoutError(f"CLI tools 45s budget exhausted during {stage}")
    return remaining


def _file_sha256(
    path: Path,
    *,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            _check_deadline(deadline, clock, f"hashing {path.name}")
            chunk = stream.read(_CHUNK_BYTES)
            _check_deadline(deadline, clock, f"hashing {path.name}")
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def compute_installed_content_sha256(
    version_dir: Path,
    *,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> str:
    """Compute deterministic SHA-256 over all files and symlinks inside version_dir."""
    if version_dir.is_symlink() or not version_dir.is_dir():
        raise ChecksumMismatchError(f"Invalid version directory: {version_dir}")
    _check_deadline(deadline, clock, "content hashing")
    entries: list[tuple[str, Path]] = []
    for root, dirs, files in os.walk(version_dir, followlinks=False):
        _check_deadline(deadline, clock, "content scan")
        root_path = Path(root)
        # Do not follow symlinks that happen to point to directories; treat them as entries below.
        kept_dirs: list[str] = []
        for dname in sorted(dirs):
            dpath = root_path / dname
            if dpath.is_symlink():
                entries.append((dpath.relative_to(version_dir).as_posix(), dpath))
            else:
                kept_dirs.append(dname)
        dirs[:] = kept_dirs
        for fname in sorted(files):
            fpath = root_path / fname
            entries.append((fpath.relative_to(version_dir).as_posix(), fpath))

    entries.sort(key=lambda item: item[0])
    overall = hashlib.sha256()
    for relpath, entry in entries:
        _check_deadline(deadline, clock, f"content hashing {relpath}")
        info = entry.lstat()
        if stat.S_ISLNK(info.st_mode):
            mode = "symlink"
            target_bytes = b"symlink:" + os.readlink(entry).encode("utf-8")
            entry_sha = hashlib.sha256(target_bytes).hexdigest()
        elif stat.S_ISREG(info.st_mode):
            mode = f"{stat.S_IMODE(info.st_mode):04o}"
            entry_sha = _file_sha256(entry, deadline=deadline, clock=clock)
        else:
            raise ChecksumMismatchError(f"Unsupported file type in cli-tools version dir: {relpath}")
        overall.update(f"{relpath}\0{mode}\0{entry_sha}\n".encode("utf-8"))
    return overall.hexdigest()


def _validate_rel_member(name: str) -> Path:
    if "\0" in name or name.startswith("/"):
        raise DownloadFailedError(f"Unsafe archive member path: {name!r}")
    # Normalize Windows separators just in case, reject drive letters or traversal.
    clean = name.replace("\\", "/").lstrip("./") if name.startswith("./") else name.replace("\\", "/")
    if clean in ("", "."):
        return Path(".")
    parts = [part for part in clean.split("/") if part not in ("", ".")]
    if any(part == ".." or ":" in part for part in parts):
        raise DownloadFailedError(f"Archive path traversal rejected: {name!r}")
    return Path(*parts)


def _check_symlink_within_dest(link_path: Path, link_target: str, dest_root: Path) -> None:
    if "\0" in link_target or os.path.isabs(link_target):
        raise DownloadFailedError(f"Unsafe symlink target in archive: {link_target!r}")
    resolved_root = dest_root.resolve()
    resolved_target = (link_path.parent / link_target).resolve()
    if resolved_target != resolved_root and not resolved_target.is_relative_to(resolved_root):
        raise DownloadFailedError(f"Escaping symlink in archive: {link_target!r}")


def _copy_stream_with_deadline(
    src,
    out,
    *,
    deadline: float | None,
    clock: Callable[[], float],
    stage: str,
) -> None:
    while True:
        _check_deadline(deadline, clock, stage)
        chunk = src.read(_CHUNK_BYTES)
        _check_deadline(deadline, clock, stage)
        if not chunk:
            break
        out.write(chunk)


def _extract_tar(
    archive_path: Path,
    dest_dir: Path,
    mode: str,
    *,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    dest_root = dest_dir.resolve()
    with tarfile.open(archive_path, mode) as tf:
        deferred_symlinks: list[tuple[Path, str]] = []
        while True:
            _check_deadline(deadline, clock, "archive extraction")
            member = tf.next()
            if member is None:
                break
            _check_deadline(deadline, clock, "archive extraction")
            rel = _validate_rel_member(member.name)
            if rel == Path("."):
                continue
            target_path = dest_dir / rel
            if not target_path.parent.resolve().is_relative_to(dest_root):
                raise DownloadFailedError(f"Archive member escapes destination: {member.name!r}")
            if member.isdir():
                target_path.mkdir(parents=True, exist_ok=True)
            elif member.issym():
                _check_symlink_within_dest(target_path, member.linkname, dest_dir)
                target_path.parent.mkdir(parents=True, exist_ok=True)
                if os.path.lexists(target_path):
                    target_path.unlink()
                os.symlink(member.linkname, target_path)
                deferred_symlinks.append((target_path, member.linkname))
            elif member.islnk():
                link_rel = _validate_rel_member(member.linkname)
                source_path = dest_dir / link_rel
                if not source_path.resolve().is_relative_to(dest_root) or not source_path.is_file():
                    raise DownloadFailedError(f"Unsafe hardlink in archive: {member.name!r}")
                target_path.parent.mkdir(parents=True, exist_ok=True)
                os.link(source_path, target_path)
            elif member.isreg():
                target_path.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(member)
                if src is None:
                    raise DownloadFailedError(f"Unreadable archive member: {member.name!r}")
                with src, target_path.open("wb") as out:
                    _copy_stream_with_deadline(src, out, deadline=deadline, clock=clock, stage="archive extraction")
                fmode = stat.S_IMODE(member.mode) or 0o644
                target_path.chmod(fmode)
            else:
                raise DownloadFailedError(f"Unsupported special file in archive: {member.name!r}")
        for lpath, ltarget in deferred_symlinks:
            _check_deadline(deadline, clock, "archive extraction symlink check")
            _check_symlink_within_dest(lpath, ltarget, dest_dir)


def _extract_zip(
    archive_path: Path,
    dest_dir: Path,
    *,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    dest_root = dest_dir.resolve()
    with zipfile.ZipFile(archive_path, "r") as zf:
        for info in zf.infolist():
            _check_deadline(deadline, clock, "zip extraction")
            rel = _validate_rel_member(info.filename)
            if rel == Path("."):
                continue
            target_path = dest_dir / rel
            if not target_path.parent.resolve().is_relative_to(dest_root):
                raise DownloadFailedError(f"Zip member escapes destination: {info.filename!r}")
            unix_mode = info.external_attr >> 16
            if info.is_dir():
                target_path.mkdir(parents=True, exist_ok=True)
            elif stat.S_ISLNK(unix_mode):
                link_target = zf.read(info).decode("utf-8")
                _check_symlink_within_dest(target_path, link_target, dest_dir)
                target_path.parent.mkdir(parents=True, exist_ok=True)
                if os.path.lexists(target_path):
                    target_path.unlink()
                os.symlink(link_target, target_path)
            else:
                target_path.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, target_path.open("wb") as out:
                    _copy_stream_with_deadline(src, out, deadline=deadline, clock=clock, stage="zip extraction")
                fmode = stat.S_IMODE(unix_mode) or 0o644
                target_path.chmod(fmode)


def _ensure_entrypoint_binary(
    dest_dir: Path,
    tool: str,
    bin_name: str,
    *,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    _check_deadline(deadline, clock, "entrypoint resolution")
    entry = dest_dir / bin_name
    if entry.is_symlink():
        _check_symlink_within_dest(entry, os.readlink(entry), dest_dir)
        resolved = entry.resolve()
        if not resolved.is_file():
            raise DownloadFailedError(f"Missing target for {bin_name} symlink")
        resolved.chmod(stat.S_IMODE(resolved.stat().st_mode) | 0o755)
        return
    if entry.is_file():
        entry.chmod(stat.S_IMODE(entry.stat().st_mode) | 0o755)
        return

    candidates = SEARCH_BIN_CANDIDATES.get(tool, (bin_name,))
    found: Path | None = None
    all_files: list[Path] = []
    for root, _, files in os.walk(dest_dir, followlinks=False):
        _check_deadline(deadline, clock, "entrypoint scan")
        root_path = Path(root)
        for fname in sorted(files):
            candidate = root_path / fname
            if candidate.is_file() and not candidate.is_symlink():
                all_files.append(candidate)
                if fname in candidates and found is None:
                    found = candidate
    if found is None and len(all_files) == 1:
        found = all_files[0]
    if found is None:
        raise DownloadFailedError(f"Could not locate {bin_name} executable inside {tool} package")
    found.chmod(stat.S_IMODE(found.stat().st_mode) | 0o755)
    rel_target = os.path.relpath(found, start=dest_dir)
    os.symlink(rel_target, entry)


def safe_extract(
    archive_path: Path,
    dest_dir: Path,
    tool: str,
    bin_name: str,
    url: str = "",
    *,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Safely unpack archive (tar.gz, tar.xz, tar, zip) or single binary into dest_dir."""
    _check_deadline(deadline, clock, "unpack start")
    dest_dir.mkdir(parents=True, exist_ok=True)
    lower = url.lower().split("?", 1)[0]
    extracted = False
    if tarfile.is_tarfile(archive_path) or lower.endswith((".tar.gz", ".tgz", ".tar.xz", ".txz", ".tar")):
        if lower.endswith((".tar.gz", ".tgz")):
            _extract_tar(archive_path, dest_dir, "r:gz", deadline=deadline, clock=clock)
            extracted = True
        elif lower.endswith((".tar.xz", ".txz")):
            _extract_tar(archive_path, dest_dir, "r:xz", deadline=deadline, clock=clock)
            extracted = True
        elif lower.endswith(".tar"):
            _extract_tar(archive_path, dest_dir, "r:", deadline=deadline, clock=clock)
            extracted = True
        elif tarfile.is_tarfile(archive_path):
            _extract_tar(archive_path, dest_dir, "r:*", deadline=deadline, clock=clock)
            extracted = True
    elif zipfile.is_zipfile(archive_path) or lower.endswith(".zip"):
        _extract_zip(archive_path, dest_dir, deadline=deadline, clock=clock)
        extracted = True

    if not extracted:
        target = dest_dir / bin_name
        with archive_path.open("rb") as src, target.open("wb") as out:
            _copy_stream_with_deadline(src, out, deadline=deadline, clock=clock, stage="binary copy")
        target.chmod(0o755)

    _ensure_entrypoint_binary(dest_dir, tool, bin_name, deadline=deadline, clock=clock)


def _set_response_timeout(response: Any, remaining_sec: float) -> None:
    timeout = max(0.01, remaining_sec)
    fp = getattr(response, "fp", None)
    raw = getattr(fp, "raw", None)
    for target in (getattr(raw, "_sock", None), getattr(response, "_sock", None)):
        if target is not None and hasattr(target, "settimeout"):
            try:
                target.settimeout(timeout)
            except OSError:
                pass


def default_downloader(
    url: str,
    dest_path: Path,
    *,
    connect_timeout: float = HTTP_CONNECT_TIMEOUT_SEC,
    deadline: float,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    if not (url.startswith("https://") or url.startswith("http://")):
        raise DownloadFailedError(f"Unsupported cli-tools URL scheme: {url!r}")
    remaining = _check_deadline(deadline, clock, "download connect")
    timeout = max(0.01, min(connect_timeout, remaining))
    req = urllib.request.Request(url, headers={"User-Agent": "agentsee-cli-tools-bootstrap/1"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response, dest_path.open("wb") as out:
            read_fn = getattr(response, "read1", response.read)
            while True:
                rem = _check_deadline(deadline, clock, "download read")
                _set_response_timeout(response, rem)
                chunk = read_fn(_CHUNK_BYTES)
                _check_deadline(deadline, clock, "download read")
                if not chunk:
                    break
                out.write(chunk)
    except InitTimeoutError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", None)
        if isinstance(exc, TimeoutError) or isinstance(reason, TimeoutError) or clock() >= deadline:
            raise InitTimeoutError(f"Download timed out for {url}") from exc
        raise DownloadFailedError(f"Failed downloading {url}: {exc}") from exc


def _validate_pin_spec(tool: str, pin: Any) -> tuple[str, str, str, str]:
    if not _SAFE_TOKEN_RE.fullmatch(tool):
        raise ValueError(f"Invalid CLI tool name: {tool!r}")
    if not isinstance(pin, dict):
        raise ValueError(f"Invalid pin object for {tool}")
    version = pin.get("version")
    url = pin.get("url")
    archive_sha256 = pin.get("sha256")
    bin_name = pin.get("binName") or DEFAULT_BIN_NAMES.get(tool, tool)
    if (
        not isinstance(version, str)
        or not _SAFE_TOKEN_RE.fullmatch(version)
        or not isinstance(url, str)
        or not url
        or not isinstance(archive_sha256, str)
        or not _SHA256_RE.fullmatch(archive_sha256)
        or not isinstance(bin_name, str)
        or not _SAFE_TOKEN_RE.fullmatch(bin_name)
    ):
        raise ValueError(f"Invalid pin fields for {tool}")
    return version, url, archive_sha256, bin_name


def _version_key(version: str, archive_sha256: str) -> str:
    return f"{version}-{archive_sha256[:12]}"


def _cleanup_stale_tmps(root: Path) -> None:
    for item in root.iterdir():
        if item.name.startswith(".tmp."):
            if item.is_symlink() or not item.is_dir():
                item.unlink(missing_ok=True)
            else:
                shutil.rmtree(item, ignore_errors=True)


def _prune_old_versions(
    root: Path,
    tool: str,
    versions_index: dict[str, Any],
    keep_keys: list[str],
) -> None:
    tool_versions_dir = root / "versions" / tool
    tool_index = versions_index.setdefault("tools", {}).setdefault(tool, {})
    ordered_keep: list[str] = []
    for key in keep_keys:
        if key and key not in ordered_keep:
            ordered_keep.append(key)
    # Fill remaining retention slots (current + 1 previous) using latest installedAt.
    if len(ordered_keep) < RETAIN_VERSIONS:
        remaining_keys = [
            key
            for key, _ in sorted(
                tool_index.items(),
                key=lambda pair: (str(pair[1].get("installedAt", "")), pair[0]),
                reverse=True,
            )
            if key not in ordered_keep
        ]
        ordered_keep.extend(remaining_keys[: RETAIN_VERSIONS - len(ordered_keep)])
    keep_set = set(ordered_keep[:RETAIN_VERSIONS])

    if tool_versions_dir.is_dir():
        for entry in list(tool_versions_dir.iterdir()):
            if entry.name not in keep_set:
                if entry.is_symlink() or not entry.is_dir():
                    entry.unlink(missing_ok=True)
                else:
                    shutil.rmtree(entry, ignore_errors=True)
    for key in list(tool_index):
        if key not in keep_set:
            tool_index.pop(key, None)


def _verify_cached_version(
    root: Path,
    tool: str,
    version: str,
    archive_sha256: str,
    expected_content_sha256: str | None,
    tool_index: dict[str, Any],
    *,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[Path, str] | None:
    _check_deadline(deadline, clock, f"cache verification for {tool}")
    key = _version_key(version, archive_sha256)
    version_dir = root / "versions" / tool / key
    if not version_dir.is_dir() or version_dir.is_symlink():
        return None
    indexed = tool_index.get(key)
    if expected_content_sha256 is None:
        if not isinstance(indexed, dict):
            return None
        if indexed.get("version") != version or indexed.get("archiveSha256") != archive_sha256:
            return None
        expected_content_sha256 = indexed.get("installedContentSha256")
    elif isinstance(indexed, dict) and indexed.get("installedContentSha256") not in (None, expected_content_sha256):
        return None
    if not isinstance(expected_content_sha256, str) or not _SHA256_RE.fullmatch(expected_content_sha256):
        return None
    actual = compute_installed_content_sha256(version_dir, deadline=deadline, clock=clock)
    if actual != expected_content_sha256:
        return None
    return version_dir, actual


def _remove_tool_bin_symlinks(root: Path, tool: str, preferred_bin: str | None = None) -> None:
    if preferred_bin:
        _remove_symlink(root / "bin" / preferred_bin)
    bin_dir = root / "bin"
    if not bin_dir.is_dir():
        return
    prefix = f"../current/{tool}/"
    for entry in list(bin_dir.iterdir()):
        if entry.is_symlink():
            try:
                if os.readlink(entry).startswith(prefix):
                    _remove_symlink(entry)
            except OSError:
                pass


def _commit_activations(
    root: Path,
    transitions: list[dict[str, Any]],
    installed_pins: dict[str, Any],
    pins_path: Path,
) -> None:
    """Commit symlink + installed-pins.json updates with a crash-recoverable journal."""
    if not transitions:
        return
    pending_path = root / PENDING_ACTIVATION_REL
    _atomic_write_json(pending_path, {"schemaVersion": 1, "transitions": transitions})
    for item in transitions:
        tool = item["tool"]
        bin_name = item.get("binName") or DEFAULT_BIN_NAMES.get(tool, tool)
        target_key = item.get("targetKey")
        current_link = root / "current" / tool
        bin_link = root / "bin" / bin_name
        if target_key is None:
            _remove_tool_bin_symlinks(root, tool, bin_name)
            _remove_symlink(current_link)
            installed_pins[tool] = None
        else:
            _atomic_symlink(f"../versions/{tool}/{target_key}", current_link)
            _atomic_symlink(f"../current/{tool}/{bin_name}", bin_link)
            installed_pins[tool] = item["pin"]
    _atomic_write_json(pins_path, installed_pins)
    pending_path.unlink(missing_ok=True)
    _fsync_dir(pending_path.parent)


def _apply_pending_activation(
    root: Path,
    versions_index: dict[str, Any],
    installed_pins: dict[str, Any],
    corrupted_tools: set[str],
    *,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    pending_path = root / PENDING_ACTIVATION_REL
    if not pending_path.is_file():
        return False
    changed = False
    try:
        payload = json.loads(pending_path.read_text(encoding="utf-8"))
        transitions = payload.get("transitions") if isinstance(payload, dict) else None
    except (OSError, ValueError):
        transitions = None

    tools_index = versions_index.get("tools", {}) if isinstance(versions_index.get("tools"), dict) else {}
    if isinstance(transitions, list):
        for item in transitions:
            _check_deadline(deadline, clock, "pending activation recovery")
            if not isinstance(item, dict) or not _SAFE_TOKEN_RE.fullmatch(str(item.get("tool", ""))):
                continue
            tool = item["tool"]
            bin_name = item.get("binName") or DEFAULT_BIN_NAMES.get(tool, tool)
            target_key = item.get("targetKey")
            current_link = root / "current" / tool
            bin_link = root / "bin" / bin_name
            if target_key is None:
                _remove_tool_bin_symlinks(root, tool, bin_name)
                _remove_symlink(current_link)
                installed_pins[tool] = None
                changed = True
                continue
            pin = item.get("pin")
            if isinstance(pin, dict) and _SHA256_RE.fullmatch(str(pin.get("installedContentSha256") or "")):
                tool_index = tools_index.get(tool, {}) if isinstance(tools_index, dict) else {}
                verified = _verify_cached_version(
                    root,
                    tool,
                    str(pin.get("version") or ""),
                    str(pin.get("archiveSha256") or ""),
                    pin["installedContentSha256"],
                    tool_index,
                    deadline=deadline,
                    clock=clock,
                )
            else:
                verified = None
            if verified is None:
                corrupted_tools.add(tool)
                _remove_tool_bin_symlinks(root, tool, bin_name)
                _remove_symlink(current_link)
                installed_pins[tool] = None
                changed = True
                continue
            _atomic_symlink(f"../versions/{tool}/{target_key}", current_link)
            _atomic_symlink(f"../current/{tool}/{bin_name}", bin_link)
            installed_pins[tool] = pin
            changed = True

    pending_path.unlink(missing_ok=True)
    _fsync_dir(pending_path.parent)
    return changed


def _reconcile_installed_pins(
    root: Path,
    versions_index: dict[str, Any],
    installed_pins: dict[str, Any],
    *,
    deactivate_corrupted: bool = False,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[bool, set[str]]:
    """Repair crash-window drift between current/<tool> symlinks, bin/<tool>, and installed-pins.json."""
    corrupted_tools: set[str] = set()
    changed = _apply_pending_activation(
        root, versions_index, installed_pins, corrupted_tools, deadline=deadline, clock=clock
    )
    tools_index = versions_index.get("tools", {}) if isinstance(versions_index.get("tools"), dict) else {}
    current_dir = root / "current"
    known_tools = set(installed_pins)
    if current_dir.is_dir():
        known_tools |= {entry.name for entry in current_dir.iterdir() if _SAFE_TOKEN_RE.fullmatch(entry.name)}

    for tool in sorted(known_tools):
        _check_deadline(deadline, clock, f"pin reconciliation for {tool}")
        current_link = current_dir / tool
        if not current_link.is_symlink():
            if os.path.lexists(current_link):
                corrupted_tools.add(tool)
                if deactivate_corrupted:
                    _remove_tool_bin_symlinks(root, tool)
                    _remove_symlink(current_link)
                    installed_pins[tool] = None
                    changed = True
            else:
                _remove_tool_bin_symlinks(root, tool)
                if installed_pins.get(tool) is not None:
                    installed_pins[tool] = None
                    changed = True
            continue
        raw_target = os.readlink(current_link)
        resolved = (current_link.parent / raw_target).resolve()
        tool_versions_root = (root / "versions" / tool).resolve()
        key = resolved.name if resolved.parent == tool_versions_root else None
        tool_index = tools_index.get(tool, {}) if isinstance(tools_index, dict) else {}
        indexed = tool_index.get(key) if (key and isinstance(tool_index, dict)) else None
        version = indexed.get("version") if isinstance(indexed, dict) else None
        archive_sha256 = indexed.get("archiveSha256") if isinstance(indexed, dict) else None
        bin_name = (indexed.get("binName") if isinstance(indexed, dict) else None) or DEFAULT_BIN_NAMES.get(tool, tool)
        verified = None
        if (
            key is not None
            and isinstance(version, str)
            and _SHA256_RE.fullmatch(str(archive_sha256 or ""))
        ):
            verified = _verify_cached_version(
                root, tool, version, archive_sha256, None, tool_index, deadline=deadline, clock=clock
            )
        if verified is None:
            corrupted_tools.add(tool)
            if deactivate_corrupted:
                _remove_tool_bin_symlinks(root, tool, bin_name)
                _remove_symlink(current_link)
                installed_pins[tool] = None
                changed = True
            continue
        version_dir, actual_sha = verified
        expected_pin = {
            "version": version,
            "archiveSha256": archive_sha256,
            "installedContentSha256": actual_sha,
            "activePath": str(version_dir),
        }
        bin_link = root / "bin" / bin_name
        expected_bin_target = f"../current/{tool}/{bin_name}"
        if not (bin_link.is_symlink() and os.readlink(bin_link) == expected_bin_target):
            _atomic_symlink(expected_bin_target, bin_link)
        if installed_pins.get(tool) != expected_pin:
            installed_pins[tool] = expected_pin
            changed = True
    return changed, corrupted_tools


def reconcile_and_read_pins(
    root: Path,
    *,
    lock_timeout_sec: float = LOCK_TIMEOUT_SEC,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Acquire .install.lock, reconcile pending/drifted/corrupted state, and return consistent baseline pins."""
    root = Path(root)
    for subdir in ("versions", "current", "bin", "metadata"):
        (root / subdir).mkdir(parents=True, exist_ok=True)
    pins_path = root / "installed-pins.json"
    index_path = root / "metadata" / "versions-index.json"
    with acquire_install_lock(root / ".install.lock", timeout_sec=lock_timeout_sec, clock=clock):
        _cleanup_stale_tmps(root)
        versions_index = _read_json_dict(index_path)
        if versions_index.get("schemaVersion") != 1 or not isinstance(versions_index.get("tools"), dict):
            versions_index = {"schemaVersion": 1, "tools": {}}
        installed_pins = _read_json_dict(pins_path)
        changed, _ = _reconcile_installed_pins(
            root, versions_index, installed_pins, deactivate_corrupted=True, deadline=None, clock=clock
        )
        if changed or not pins_path.is_file():
            _atomic_write_json(pins_path, installed_pins)
        return dict(installed_pins)


def _apply_rollback_target(
    root: Path,
    rollback_data: dict[str, Any],
    versions_index: dict[str, Any],
    installed_pins: dict[str, Any],
    pins_path: Path,
    *,
    expected_tools: set[str] | frozenset[str] = (),
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[bool, dict[str, Any]]:
    _check_deadline(deadline, clock, "rollback validation")
    if not isinstance(rollback_data, dict) or "baselineInstalledCliTools" not in rollback_data:
        raise ChecksumMismatchError("rollback-target.json must contain baselineInstalledCliTools")
    raw_targets = rollback_data["baselineInstalledCliTools"]
    if not isinstance(raw_targets, dict) or not raw_targets:
        raise ChecksumMismatchError("rollback-target.json baselineInstalledCliTools must be a non-empty snapshot")

    current_dir = root / "current"
    required_tools = set(expected_tools) | {k for k in installed_pins if _SAFE_TOKEN_RE.fullmatch(k)}
    if current_dir.is_dir():
        required_tools |= {entry.name for entry in current_dir.iterdir() if _SAFE_TOKEN_RE.fullmatch(entry.name)}
    missing_tools = sorted(tool for tool in required_tools if tool not in raw_targets)
    if missing_tools:
        raise ChecksumMismatchError(f"Incomplete rollback snapshot; missing baseline entries for {missing_tools}")

    tools_index = versions_index.setdefault("tools", {})
    validated_plan: dict[str, tuple[str, str, str, Path, str] | None] = {}
    tool_statuses: dict[str, Any] = {}
    overall_ok = True
    first_reason: str | None = None

    # Phase 1: validate EVERY baseline entry before mutating ANY symlink or receipt.
    for tool in sorted(raw_targets):
        _check_deadline(deadline, clock, f"rollback validation for {tool}")
        if not _SAFE_TOKEN_RE.fullmatch(tool):
            overall_ok = False
            first_reason = first_reason or "checksum_mismatch"
            tool_statuses[tool] = {"version": _active_version_or_none(installed_pins, tool), "status": "degraded", "reason": "checksum_mismatch", "error": "Invalid rollback tool key"}
            continue
        target = raw_targets[tool]
        if target is None:
            validated_plan[tool] = None
            tool_statuses[tool] = {"version": None, "status": "ok"}
            continue
        if not isinstance(target, dict):
            overall_ok = False
            first_reason = first_reason or "checksum_mismatch"
            tool_statuses[tool] = {
                "version": _active_version_or_none(installed_pins, tool),
                "status": "degraded",
                "reason": "checksum_mismatch",
                "error": "Invalid rollback target entry",
            }
            continue
        version = target.get("version")
        archive_sha256 = target.get("archiveSha256")
        content_sha256 = target.get("installedContentSha256")
        bin_name = target.get("binName") or DEFAULT_BIN_NAMES.get(tool, tool)
        if (
            not isinstance(version, str)
            or not _SAFE_TOKEN_RE.fullmatch(version)
            or not _SHA256_RE.fullmatch(str(archive_sha256 or ""))
            or not _SHA256_RE.fullmatch(str(content_sha256 or ""))
            or not isinstance(bin_name, str)
            or not _SAFE_TOKEN_RE.fullmatch(bin_name)
        ):
            overall_ok = False
            first_reason = first_reason or "checksum_mismatch"
            tool_statuses[tool] = {
                "version": _active_version_or_none(installed_pins, tool),
                "status": "degraded",
                "reason": "checksum_mismatch",
                "error": "Incomplete rollback target pin",
            }
            continue

        verified = _verify_cached_version(
            root, tool, version, archive_sha256, content_sha256, tools_index.get(tool, {}),
            deadline=deadline, clock=clock,
        )
        if verified is None:
            overall_ok = False
            first_reason = first_reason or "checksum_mismatch"
            tool_statuses[tool] = {
                "version": _active_version_or_none(installed_pins, tool),
                "status": "degraded",
                "reason": "checksum_mismatch",
                "error": f"Cached baseline {version} missing or failed installedContentSha256",
            }
            continue
        version_dir, actual_sha = verified
        validated_plan[tool] = (version, archive_sha256, actual_sha, version_dir, bin_name)
        tool_statuses[tool] = {"version": version, "status": "ok"}

    if not overall_ok:
        return False, {
            "status": "degraded",
            "reason": first_reason or "checksum_mismatch",
            "rollbackMode": True,
            "tools": tool_statuses,
        }

    # Phase 2: apply all validated baseline transitions via pending-activation journal.
    _check_deadline(deadline, clock, "rollback symlink activation")
    transitions: list[dict[str, Any]] = []
    for tool in sorted(validated_plan):
        entry = validated_plan[tool]
        default_bin = DEFAULT_BIN_NAMES.get(tool, tool)
        if entry is None:
            transitions.append({"tool": tool, "binName": default_bin, "targetKey": None, "pin": None})
            continue
        version, archive_sha256, actual_sha, version_dir, bin_name = entry
        key = _version_key(version, archive_sha256)
        transitions.append({
            "tool": tool,
            "binName": bin_name,
            "targetKey": key,
            "pin": {
                "version": version,
                "archiveSha256": archive_sha256,
                "installedContentSha256": actual_sha,
                "activePath": str(version_dir),
            },
        })
    _commit_activations(root, transitions, installed_pins, pins_path)

    return True, {
        "status": "ok",
        "reason": None,
        "rollbackMode": True,
        "tools": tool_statuses,
    }


def _active_version_or_none(installed_pins: dict[str, Any], tool: str) -> str | None:
    entry = installed_pins.get(tool)
    return entry.get("version") if isinstance(entry, dict) else None


def bootstrap(
    root: Path,
    cli_tools: dict[str, Any],
    *,
    best_effort: bool = False,
    budget_sec: float = CLI_TOOLS_INIT_BUDGET_SEC,
    lock_timeout_sec: float = LOCK_TIMEOUT_SEC,
    downloader: Callable[..., None] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[int, dict[str, Any]]:
    """Synchronize pinned CLI tools onto the persistent cli-tools volume."""
    root = Path(root)
    for subdir in ("versions", "current", "bin", "metadata"):
        (root / subdir).mkdir(parents=True, exist_ok=True)
    pins_path = root / "installed-pins.json"
    status_path = root / "status.json"
    index_path = root / "metadata" / "versions-index.json"
    rollback_path = root / "rollback-target.json"
    lock_path = root / ".install.lock"
    download_fn = downloader or default_downloader
    dl_accepts_clock = downloader is None or "clock" in inspect.signature(download_fn).parameters
    deadline = clock() + budget_sec

    try:
        lock_budget = min(lock_timeout_sec, max(0.0, deadline - clock()))
        ctx = acquire_install_lock(lock_path, timeout_sec=lock_budget, clock=clock)
        with ctx:
            _cleanup_stale_tmps(root)
            versions_index = _read_json_dict(index_path)
            if versions_index.get("schemaVersion") != 1 or not isinstance(versions_index.get("tools"), dict):
                versions_index = {"schemaVersion": 1, "tools": {}}
            installed_pins = _read_json_dict(pins_path)
            reconciled, corrupted_tools = _reconcile_installed_pins(
                root, versions_index, installed_pins, deactivate_corrupted=False, deadline=deadline, clock=clock
            )
            if reconciled:
                _atomic_write_json(pins_path, installed_pins)

            if rollback_path.is_file():
                try:
                    rollback_data = json.loads(rollback_path.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    raise ChecksumMismatchError(f"Unreadable rollback-target.json: {exc}") from exc
                overall_ok, status_payload = _apply_rollback_target(
                    root,
                    rollback_data,
                    versions_index,
                    installed_pins,
                    pins_path,
                    expected_tools=set(cli_tools),
                    deadline=deadline,
                    clock=clock,
                )
                _atomic_write_json(status_path, status_payload)
                return (0 if (overall_ok or best_effort) else 1), status_payload

            tool_statuses: dict[str, Any] = {}
            overall_ok = True
            first_reason: str | None = None
            sorted_tools = sorted(cli_tools)
            for orphan_corrupted in sorted(corrupted_tools - set(cli_tools)):
                _commit_activations(
                    root,
                    [{"tool": orphan_corrupted, "binName": DEFAULT_BIN_NAMES.get(orphan_corrupted, orphan_corrupted), "targetKey": None, "pin": None}],
                    installed_pins,
                    pins_path,
                )
            for idx, tool in enumerate(sorted_tools):
                pin = cli_tools[tool]
                active_was_corrupted = tool in corrupted_tools
                active_bin_hint = DEFAULT_BIN_NAMES.get(tool, tool)
                if isinstance(pin, dict) and isinstance(pin.get("binName"), str) and _SAFE_TOKEN_RE.fullmatch(pin["binName"]):
                    active_bin_hint = pin["binName"]

                if pin is None:
                    if active_was_corrupted:
                        _commit_activations(
                            root,
                            [{"tool": tool, "binName": active_bin_hint, "targetKey": None, "pin": None}],
                            installed_pins,
                            pins_path,
                        )
                    else:
                        installed_pins.setdefault(tool, None)
                    tool_statuses[tool] = {"version": _active_version_or_none(installed_pins, tool), "status": "ok"}
                    continue
                try:
                    _check_deadline(deadline, clock, f"sync {tool}")
                    version, url, archive_sha256, bin_name = _validate_pin_spec(tool, pin)
                    active_bin_hint = bin_name
                    target_key = _version_key(version, archive_sha256)
                    tool_index = versions_index["tools"].setdefault(tool, {})
                    current_pin = installed_pins.get(tool)
                    current_link = root / "current" / tool
                    bin_link = root / "bin" / bin_name

                    # 1. Active cache hit check.
                    if (
                        not active_was_corrupted
                        and isinstance(current_pin, dict)
                        and current_pin.get("version") == version
                        and current_pin.get("archiveSha256") == archive_sha256
                        and current_link.is_symlink()
                        and current_link.resolve() == (root / "versions" / tool / target_key).resolve()
                    ):
                        verified = _verify_cached_version(
                            root,
                            tool,
                            version,
                            archive_sha256,
                            current_pin.get("installedContentSha256"),
                            tool_index,
                            deadline=deadline,
                            clock=clock,
                        )
                        if verified is not None:
                            _check_deadline(deadline, clock, f"activation of {tool}")
                            if not (bin_link.is_symlink() and os.readlink(bin_link) == f"../current/{tool}/{bin_name}"):
                                _atomic_symlink(f"../current/{tool}/{bin_name}", bin_link)
                            tool_statuses[tool] = {"version": version, "status": "ok", "cached": True}
                            continue
                        active_was_corrupted = True

                    # 2. Offline switch if already cached in versions/ + versions-index.json.
                    cached = _verify_cached_version(
                        root, tool, version, archive_sha256, None, tool_index, deadline=deadline, clock=clock
                    )
                    prev_key = None
                    if (
                        not active_was_corrupted
                        and isinstance(current_pin, dict)
                        and current_pin.get("version")
                        and current_pin.get("archiveSha256")
                    ):
                        prev_key = _version_key(current_pin["version"], current_pin["archiveSha256"])

                    if cached is not None:
                        version_dir, content_sha = cached
                        _check_deadline(deadline, clock, f"offline activation of {tool}")
                        pin_record = {
                            "version": version,
                            "archiveSha256": archive_sha256,
                            "installedContentSha256": content_sha,
                            "activePath": str(version_dir),
                        }
                        _commit_activations(
                            root,
                            [{"tool": tool, "binName": bin_name, "targetKey": target_key, "pin": pin_record}],
                            installed_pins,
                            pins_path,
                        )
                        _prune_old_versions(root, tool, versions_index, [target_key, prev_key or ""])
                        _atomic_write_json(index_path, versions_index)
                        tool_statuses[tool] = {"version": version, "status": "ok", "cached": True}
                        continue

                    # 3. Download, verify archiveSha256 BEFORE unpack, unpack, compute installedContentSha256.
                    _check_deadline(deadline, clock, f"pre-download {tool}")
                    tmp_dir = root / f".tmp.{tool}.{os.getpid()}"
                    tmp_dir.mkdir(parents=True, exist_ok=True)
                    try:
                        archive_path = tmp_dir / "archive"
                        dl_kwargs: dict[str, Any] = {"connect_timeout": HTTP_CONNECT_TIMEOUT_SEC, "deadline": deadline}
                        if dl_accepts_clock:
                            dl_kwargs["clock"] = clock
                        download_fn(url, archive_path, **dl_kwargs)
                        _check_deadline(deadline, clock, f"post-download {tool}")
                        actual_archive_sha = _file_sha256(archive_path, deadline=deadline, clock=clock)
                        if actual_archive_sha != archive_sha256:
                            raise ChecksumMismatchError(
                                f"Archive SHA-256 mismatch for {tool}: expected {archive_sha256}, got {actual_archive_sha}"
                            )
                        _check_deadline(deadline, clock, f"pre-unpack {tool}")
                        unpacked_dir = tmp_dir / "unpacked"
                        safe_extract(archive_path, unpacked_dir, tool, bin_name, url, deadline=deadline, clock=clock)
                        content_sha = compute_installed_content_sha256(unpacked_dir, deadline=deadline, clock=clock)
                        _check_deadline(deadline, clock, f"staging {tool}")

                        tool_versions_parent = root / "versions" / tool
                        tool_versions_parent.mkdir(parents=True, exist_ok=True)
                        dest_dir = tool_versions_parent / target_key
                        if os.path.lexists(dest_dir):
                            stale_dir = tmp_dir / "stale"
                            os.replace(dest_dir, stale_dir)
                        os.replace(unpacked_dir, dest_dir)
                        _fsync_dir(tool_versions_parent)
                    finally:
                        shutil.rmtree(tmp_dir, ignore_errors=True)

                    installed_at = datetime.now(timezone.utc).isoformat()
                    tool_index[target_key] = {
                        "version": version,
                        "archiveSha256": archive_sha256,
                        "installedContentSha256": content_sha,
                        "path": str(dest_dir),
                        "binName": bin_name,
                        "installedAt": installed_at,
                    }
                    _atomic_write_json(index_path, versions_index)
                    _check_deadline(deadline, clock, f"activation of {tool}")
                    pin_record = {
                        "version": version,
                        "archiveSha256": archive_sha256,
                        "installedContentSha256": content_sha,
                        "activePath": str(dest_dir),
                    }
                    _commit_activations(
                        root,
                        [{"tool": tool, "binName": bin_name, "targetKey": target_key, "pin": pin_record}],
                        installed_pins,
                        pins_path,
                    )
                    _prune_old_versions(root, tool, versions_index, [target_key, prev_key or ""])
                    _atomic_write_json(index_path, versions_index)
                    tool_statuses[tool] = {"version": version, "status": "ok", "cached": False}

                except (InitTimeoutError, ChecksumMismatchError, DownloadFailedError, OSError, ValueError) as exc:
                    overall_ok = False
                    reason = getattr(exc, "reason", "download_failed")
                    if active_was_corrupted:
                        # Never keep a symlink pointing to an active version that failed integrity verification.
                        _commit_activations(
                            root,
                            [{"tool": tool, "binName": active_bin_hint, "targetKey": None, "pin": None}],
                            installed_pins,
                            pins_path,
                        )
                        if not isinstance(exc, InitTimeoutError):
                            reason = "checksum_mismatch"
                    elif tool not in installed_pins:
                        installed_pins[tool] = None
                    first_reason = first_reason or reason
                    tool_statuses[tool] = {
                        "version": _active_version_or_none(installed_pins, tool),
                        "status": "degraded",
                        "reason": reason,
                        "error": str(exc)[:200],
                    }
                    if active_was_corrupted:
                        tool_statuses[tool]["deactivatedCorruptedActive"] = True
                    if isinstance(exc, InitTimeoutError):
                        for rest_tool in sorted_tools[idx + 1 :]:
                            if rest_tool in corrupted_tools:
                                rest_pin = cli_tools.get(rest_tool)
                                rest_bin = (
                                    rest_pin.get("binName")
                                    if isinstance(rest_pin, dict) and isinstance(rest_pin.get("binName"), str)
                                    else DEFAULT_BIN_NAMES.get(rest_tool, rest_tool)
                                )
                                _commit_activations(
                                    root,
                                    [{"tool": rest_tool, "binName": rest_bin, "targetKey": None, "pin": None}],
                                    installed_pins,
                                    pins_path,
                                )
                            elif rest_tool not in installed_pins:
                                installed_pins[rest_tool] = None
                            tool_statuses[rest_tool] = {
                                "version": _active_version_or_none(installed_pins, rest_tool),
                                "status": "degraded",
                                "reason": "init_timeout",
                                "error": "CLI tools 45s budget exhausted",
                            }
                        break

            _atomic_write_json(pins_path, installed_pins)
            status_payload = {
                "status": "ok" if overall_ok else "degraded",
                "reason": None if overall_ok else (first_reason or "download_failed"),
                "rollbackMode": False,
                "tools": tool_statuses,
            }
            _atomic_write_json(status_path, status_payload)
            return (0 if (overall_ok or best_effort) else 1), status_payload
    except InitTimeoutError as exc:
        installed_pins = _read_json_dict(pins_path)
        tool_statuses = {
            tool: {
                "version": _active_version_or_none(installed_pins, tool),
                "status": "degraded",
                "reason": "init_timeout",
                "error": str(exc)[:200],
            }
            for tool in sorted(cli_tools)
        }
        status_payload = {
            "status": "degraded",
            "reason": "init_timeout",
            "rollbackMode": rollback_path.is_file(),
            "tools": tool_statuses,
        }
        _atomic_write_json(status_path, status_payload)
        return (0 if best_effort else 1), status_payload
    except ChecksumMismatchError as exc:
        status_payload = {
            "status": "degraded",
            "reason": "checksum_mismatch",
            "rollbackMode": True,
            "tools": {},
            "error": str(exc)[:200],
        }
        _atomic_write_json(status_path, status_payload)
        return (0 if best_effort else 1), status_payload


def _load_cli_tools_from_args(args: argparse.Namespace) -> tuple[dict[str, Any], bool]:
    best_effort = args.best_effort
    if args.pins_json is not None:
        cli_tools = json.loads(args.pins_json) if args.pins_json.strip() else {}
    elif args.profile is not None and args.profile.is_file():
        profile = json.loads(args.profile.read_text(encoding="utf-8"))
        cli_tools = profile.get("cliTools") or {}
        if best_effort is None:
            best_effort = bool(profile.get("cliToolsBestEffort", False))
    else:
        raw_env = os.environ.get("AGENTSEE_CLI_TOOLS_JSON", "")
        cli_tools = json.loads(raw_env) if raw_env.strip() else {}
    if best_effort is None:
        best_effort = os.environ.get("AGENTSEE_CLI_TOOLS_BEST_EFFORT", "").lower() in ("1", "true", "yes")
    if not isinstance(cli_tools, dict):
        raise ValueError("cliTools must be a JSON object")
    return cli_tools, bool(best_effort)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(os.environ.get("AGENTSEE_CLI_TOOLS_ROOT", str(DEFAULT_ROOT))),
    )
    parser.add_argument(
        "--profile",
        type=Path,
        default=Path(os.environ.get("AGENTSEE_WORKER_RUNTIME_PROFILE_PATH", str(DEFAULT_PROFILE_PATH))),
    )
    parser.add_argument("--pins-json", default=None)
    parser.add_argument("--best-effort", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--budget-sec", type=float, default=CLI_TOOLS_INIT_BUDGET_SEC)
    parser.add_argument("--read-pins", action="store_true", help="Reconcile under .install.lock and print installed-pins JSON.")
    args = parser.parse_args(argv)
    if args.read_pins:
        pins = reconcile_and_read_pins(args.root)
        print(json.dumps(pins, sort_keys=True))
        return 0
    cli_tools, best_effort = _load_cli_tools_from_args(args)
    code, status = bootstrap(args.root, cli_tools, best_effort=best_effort, budget_sec=args.budget_sec)
    print(json.dumps(status, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
