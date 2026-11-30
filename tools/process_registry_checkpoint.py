"""Running-process checkpoint persistence and PID-safe recovery."""

from contextlib import contextmanager
import json
import logging
import time
from typing import TYPE_CHECKING, Any, Optional

from agent.redact import redact_sensitive_text

if TYPE_CHECKING:
    from tools.process_registry import ProcessSession

logger = logging.getLogger("tools.process_registry")

_OWNERSHIP_FIELDS = ("owner_task_id", "task_id", "session_key", "parent_session_id", "handoff_note", "owner_version")


def _checkpoint_owner(record):
    return record.get("owner_task_id") or record.get("task_id")


def _checkpoint_owner_version(record):
    version = record.get("owner_version", 0)
    return version if type(version) is int and version >= 0 else 0


def _read_checkpoint(path):
    for _ in range(2):
        try:
            return json.loads(path.read_text(encoding="utf-8-sig"))
        except (FileNotFoundError, ValueError):
            return []
        except OSError:
            continue
    logger.warning("Could not read process checkpoint; recovery deferred")
    return None


class ProcessCheckpointMixin:
    def _detached_host_fate(self, pid: Optional[int], expected_start: Optional[int]) -> str:
        """Subclass supplies the live PID decision. See ProcessRegistry."""
        raise NotImplementedError

    # ----- Checkpoint (crash recovery) -----

    @contextmanager
    def _checkpoint_transaction(self):
        from hermes_cli.active_sessions import _FileLock
        from tools.process_registry import _checkpoint_path

        path = _checkpoint_path()
        with _FileLock(path.with_name(path.name + ".lock")), self._lock:
            yield path

    def _write_checkpoint(self) -> int:
        recovered = []
        try:
            with self._checkpoint_transaction() as path:
                on_disk, recovered, unresolved = self._checkpoint_state_locked(path)
                self._store_checkpoint_locked(path, on_disk, unresolved)
        except Exception as e:
            logger.debug("Failed to write checkpoint file: %s", e, exc_info=True)
        finally:
            self._start_recovered_readers(recovered)
        return len(recovered)

    def transfer_ownership(self, session_id: str, *, from_owner: str, to_owner: str, to_task_id: str,
                           to_session_key: str, note: str = "") -> Optional["ProcessSession"]:
        """Publish a running process's new owner after the checkpoint commits."""
        session = self.get(session_id)
        if session is None:
            return None
        recovered = []
        committed = None
        try:
            with self._checkpoint_transaction() as path:
                if self._running.get(session.id) is not session or session.exited:
                    return None
                on_disk, recovered, unresolved = self._checkpoint_state_locked(path)
                stored = on_disk.get(session.id)
                if session.owner_task_id != from_owner or (stored is not None and _checkpoint_owner(stored) != from_owner):
                    return None
                ownership = dict(owner_task_id=to_owner, task_id=to_task_id, session_key=to_session_key,
                                 handoff_note=note, owner_version=session.owner_version + 1)
                self._store_checkpoint_locked(path, on_disk, unresolved, handoff=(session.id, ownership))
                self._apply_ownership_locked(session, ownership)
                committed = session
        except (OSError, RuntimeError, ValueError) as e:
            logger.debug("Failed to checkpoint process handoff: %s", e, exc_info=True)
        finally:
            self._start_recovered_readers(recovered)
        return committed

    def _store_checkpoint_locked(self, path, on_disk, unresolved, *, handoff=None):
        from tools.process_registry import _CHECKPOINT_FIELDS
        from utils import atomic_json_write

        handoff_id, ownership = handoff or (None, {})
        entries = []
        for session in self._running.values():
            if session.exited and session.id != handoff_id:
                continue
            if session.host_start_time is None and session.pid_scope == "host" and session.pid:
                session.host_start_time = self._safe_host_start_time(session.pid)
            entry = {"session_id": session.id, **{f: getattr(session, f) for f in _CHECKPOINT_FIELDS}}
            if session.id == handoff_id:
                entry.update(ownership)
            # The command is for display after adoption. PID verification never reruns it.
            for field in ("command", "handoff_note"):
                entry[field] = redact_sensitive_text(entry[field], code_file=True)
            entry["owner_task_id"] = entry["owner_task_id"] or entry["task_id"]
            entries.append(entry)
        known = {*self._running, *self._finished}
        entries.extend(entry for entry in unresolved if entry["session_id"] not in known)
        entries.extend(self._foreign_handoffs(path.parent, on_disk, known))
        atomic_json_write(path, entries)

    def _foreign_handoffs(self, home, on_disk, known) -> list[dict[str, Any]]:
        """Keep the receipts for other workers' recoverable jobs."""
        from pathlib import Path
        from tools.process_registry_output_log import _exit_path, adoptable_log

        retained = []
        for session_id, entry in on_disk.items():
            if session_id in known:
                continue
            if (entry.get("pid_scope") == "sandbox" and Path(session_id).name == session_id
                    and (home / "kubernetes-sandbox" / f"job-{session_id}.json").is_file()):
                # A worker can checkpoint before it has adopted this job.
                retained.append(entry)
                continue
            log = adoptable_log(entry.get("output_log"))
            if log and Path(log).exists() and (_exit_path(log).exists() or self._detached_host_fate(
                    entry.get("pid"), entry.get("host_start_time")) == "running"):
                retained.append(entry)
        return retained

    def recover_from_checkpoint(self) -> int:
        """Adopt live processes from the owning profile's checkpoint."""
        from tools.process_registry import _checkpoint_path

        with self._lock:
            self._recovery_pending.add(_checkpoint_path())
        return self._write_checkpoint()

    def _checkpoint_state_locked(self, path):
        entries = _read_checkpoint(path)
        if entries is None:
            raise OSError("Process checkpoint is unreadable")
        if not isinstance(entries, list):
            entries = []
        on_disk = {entry["session_id"]: entry for entry in entries
                   if isinstance(entry, dict) and isinstance(entry.get("session_id"), str)}
        self._sync_checkpoint_owners_locked(on_disk)
        if path not in self._recovery_pending:
            return on_disk, [], []
        sessions, unresolved = self._load_recovered_sessions(on_disk)
        recovered = self._register_recovered_sessions(sessions)
        self._recovery_pending.discard(path)
        return on_disk, recovered, unresolved

    def _apply_ownership_locked(self, session, ownership):
        for field, value in ownership.items():
            setattr(session, field, value)
        for watcher in self.pending_watchers:
            if watcher.get("session_id") == session.id:
                watcher.update(session_key=session.session_key, parent_session_id=session.parent_session_id)

    def _sync_checkpoint_owners_locked(self, on_disk):
        for session_id, record in on_disk.items():
            session = self._running.get(session_id)
            owner = _checkpoint_owner(record)
            if session is None or not owner:
                continue
            version = _checkpoint_owner_version(record)
            if version > session.owner_version or (
                version == session.owner_version == 0 and owner != session.owner_task_id
            ):
                ownership = {field: record[field] for field in _OWNERSHIP_FIELDS if field in record}
                ownership.update(owner_task_id=owner, owner_version=version)
                self._apply_ownership_locked(session, ownership)

    def _load_recovered_sessions(self, on_disk):
        from tools.process_registry import (
            ProcessSession, _CHECKPOINT_FIELDS, _CHECKPOINT_DEFAULTS, _stop_systemd_unit,
        )
        from tools.process_registry_output_log import adoptable_log

        entries = dict(on_disk)
        sessions = list(self._recover_kubernetes_jobs(entries))
        unresolved_scope_entries: list[dict[str, Any]] = []
        for entry in entries.values():
            pid, pid_scope = entry.get("pid"), entry.get("pid_scope", "host")
            if not pid:
                continue
            # The registry is process-global, so every profile's checkpoint carries every live
            # process; a multiplexer recovering several homes must adopt each session once.
            if entry["session_id"] in self._running or entry["session_id"] in self._finished:
                continue
            if pid_scope != "host":  # in-sandbox PIDs mean nothing once the env handle is gone
                logger.info(
                    "Skipping recovery for unregistered non-host process %s", entry.get("session_id"))
                continue
            # Alive and still ours: re-attach. A start-time probe that cannot
            # be read is not proof the PID was reused — dropping it would leave
            # a live child unsupervised, and marking it exited would invent a
            # completion. A positive mismatch means the number was recycled:
            # do not adopt it and do not signal it.
            fate = self._detached_host_fate(pid, entry.get("host_start_time"))
            # A worker spawn's output log and recorded exit outlive both the spawner and the PID,
            # so its reader decides the outcome (a recycled PID is never signalled: fate != running).
            log = adoptable_log(entry.get("output_log"))
            if log:
                fate = "running"
            if fate == "reused":
                logger.info(
                    "Not recovering session %s: pid %d is alive but its "
                    "start time no longer matches — PID was recycled onto "
                    "an unrelated process; refusing to adopt or signal it.",
                    entry.get("session_id", "?"), pid)
                continue
            if fate != "running":
                systemd_unit = entry.get("systemd_unit", "")
                if systemd_unit and not _stop_systemd_unit(systemd_unit):
                    logger.warning(
                        "Could not reap persisted scope %s for dead wrapper pid %s; "
                        "retaining checkpoint entry for the next startup",
                        systemd_unit, pid)
                    unresolved_scope_entries.append(entry)
                continue
            fields = {f: entry.get(f, _CHECKPOINT_DEFAULTS[f]) for f in _CHECKPOINT_FIELDS}
            fields.update(
                command=entry.get("command", "unknown"),
                owner_task_id=entry.get("owner_task_id", "") or entry.get("task_id", ""),
                owner_version=_checkpoint_owner_version(entry),
                started_at=entry.get("started_at", time.time()))
            # detached: no Popen handle, but can report status + kill; a worker spawn's output log
            # (and recorded exit) outlives its spawner, so tail it from the start.
            fields["output_log"] = log
            session = ProcessSession(id=entry["session_id"], detached=True, **fields)
            sessions.append(session)
            logger.info("Recovered detached process: %s (pid=%d)", session.command[:60], pid)
        return sessions, unresolved_scope_entries

    def _register_recovered_sessions(self, sessions):
        from tools.process_registry import _WATCHER_ROUTE_KEYS

        recovered = []
        for session in sessions:
            if session.id in self._running or session.id in self._finished:
                continue
            self._running[session.id] = session
            recovered.append(session)
            if session.watcher_interval > 0:
                self.pending_watchers.append({
                    "session_id": session.id,
                    "check_interval": session.watcher_interval,
                    "session_key": session.session_key,
                    **{key: getattr(session, f"watcher_{key}") for key in _WATCHER_ROUTE_KEYS},
                    "notify_on_complete": session.notify_on_complete,
                    "parent_session_id": session.parent_session_id,
                })
        return recovered

    def _start_recovered_readers(self, recovered) -> None:
        for session in recovered:
            if session.sandbox_job:
                self._track_started(session, self._kubernetes_job_poller, f"proc-poller-{session.id}", checkpoint=False)
            elif session.output_log:
                self._track_started(session, self._log_reader_loop, f"proc-log-reader-{session.id}", checkpoint=False)

    def _recover_kubernetes_jobs(self, entries):
        from hermes_constants import get_hermes_home
        from tools.environments.network_transport import on_demand_sandbox_lifecycle
        from tools.process_registry import ProcessSession, _WATCHER_ROUTE_KEYS
        from tools.process_registry_kubernetes import jobs

        if not any((get_hermes_home() / "kubernetes-sandbox").glob("job-proc_*.json")):
            return
        lifecycle = on_demand_sandbox_lifecycle()
        if lifecycle is None or not lifecycle.recreates_pod:
            return
        for job in jobs(lifecycle):
            old = entries.pop(job.id, {})
            metadata = dict(job.session)
            if old.get("pid_scope") == "sandbox":
                for field in (*_OWNERSHIP_FIELDS, "persist_on_release", "watcher_interval", "notify_on_complete",
                              "watch_patterns", "heartbeat_seconds", "completion_output_chars",
                              *(f"watcher_{key}" for key in _WATCHER_ROUTE_KEYS)):
                    if field in old:
                        metadata[field] = old[field]
                metadata["owner_version"] = _checkpoint_owner_version(old)
            yield ProcessSession(id=job.id, detached=True, pid_scope="sandbox",
                                 sandbox_job=job, sandbox_lifecycle=lifecycle, **metadata)
