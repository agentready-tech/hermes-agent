"""Running-process checkpoint persistence and PID-safe recovery."""

import json
import logging
import time
from typing import Any, Dict, List, Optional

from agent.redact import redact_sensitive_text

logger = logging.getLogger("tools.process_registry")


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

    def _write_checkpoint(self, extra_entries: Optional[list[dict[str, Any]]] = None):
        """Write running process metadata to the checkpoint file atomically."""
        from tools.process_registry import _checkpoint_path, _CHECKPOINT_FIELDS

        try:
            with self._lock:
                entries = []
                for s in self._running.values():
                    if s.exited:
                        continue
                    # Backfill the start time so recovery can detect PID recycling
                    # even for sessions spawned before this field existed.
                    if s.host_start_time is None and s.pid_scope == "host" and s.pid:
                        s.host_start_time = self._safe_host_start_time(s.pid)
                    entry = {"session_id": s.id, **{f: getattr(s, f) for f in _CHECKPOINT_FIELDS}}
                    # Redact inline credentials before persisting (~/.hermes/processes.json).
                    # Recovery uses command only for display (adoption re-validates the
                    # PID, never re-runs it), so masking is lossless.
                    # See #77484.
                    entry["command"] = redact_sensitive_text(s.command, code_file=True)
                    entry["handoff_note"] = redact_sensitive_text(s.handoff_note, code_file=True)
                    entry["owner_task_id"] = s.owner_task_id or s.task_id
                    entries.append(entry)
                if extra_entries:
                    tracked_ids = {item.get("session_id") for item in entries}
                    entries.extend(item for item in extra_entries if item.get("session_id") not in tracked_ids)
                known = {*self._running, *self._finished}
            from hermes_cli.active_sessions import _FileLock
            from utils import atomic_json_write
            path = _checkpoint_path()
            # Every interpreter of the profile (owner, each managed worker) rewrites this file from
            # its own table; a worker's output-log handoff is its only path to the next one, so a
            # writer keeps the handoffs it does not track (read-merge-write under one file lock).
            with _FileLock(path.with_name(path.name + ".lock")):
                entries.extend(self._foreign_handoffs(path, known))
                atomic_json_write(path, entries)
        except Exception as e:
            logger.debug("Failed to write checkpoint file: %s", e, exc_info=True)

    def _foreign_handoffs(self, path, known) -> list[dict[str, Any]]:
        """On-disk worker handoffs this registry never tracked whose log still decides an outcome:
        the process is alive (same start time) or its recorded exit is waiting to be read."""
        from pathlib import Path
        from tools.process_registry_output_log import _exit_path, adoptable_log
        try:
            on_disk = json.loads(path.read_text(encoding="utf-8-sig"))
        except (FileNotFoundError, ValueError):
            return []
        return [entry for entry in on_disk if isinstance(entry, dict) and entry.get("session_id") not in known
                and (log := adoptable_log(entry.get("output_log"))) and Path(log).exists()
                and (_exit_path(log).exists() or self._detached_host_fate(
                    entry.get("pid"), entry.get("host_start_time")) == "running")]

    def recover_from_checkpoint(self) -> int:
        """On gateway startup, probe PIDs from the checkpoint file; returns how many
        were recovered as detached sessions."""
        from tools.process_registry import (
            ProcessSession, _CHECKPOINT_FIELDS, _checkpoint_path, _CHECKPOINT_DEFAULTS, _stop_systemd_unit,
        )
        from tools.process_registry_output_log import adoptable_log

        entries = _read_checkpoint(_checkpoint_path())
        if entries is None:
            return 0
        if not isinstance(entries, list):
            entries = []
        entries = {entry["session_id"]: entry for entry in entries
                   if isinstance(entry, dict) and isinstance(entry.get("session_id"), str)}
        sessions = list(self._recover_kubernetes_jobs(entries))
        unresolved_scope_entries: list[dict[str, Any]] = []
        for entry in entries.values():
            pid, pid_scope = entry.get("pid"), entry.get("pid_scope", "host")
            if not pid:
                continue
            # The registry is process-global, so every profile's checkpoint carries every live
            # process; a multiplexer recovering several homes must adopt each session once.
            with self._lock:
                already_tracked = entry["session_id"] in self._running or entry["session_id"] in self._finished
            if already_tracked:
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
                started_at=entry.get("started_at", time.time()))
            # detached: no Popen handle, but can report status + kill; a worker spawn's output log
            # (and recorded exit) outlives its spawner, so tail it from the start.
            fields["output_log"] = log
            session = ProcessSession(id=entry["session_id"], detached=True, **fields)
            sessions.append(session)
            logger.info("Recovered detached process: %s (pid=%d)", session.command[:60], pid)
        return self._resume_checkpoint_sessions(sessions, unresolved_scope_entries)

    def _resume_checkpoint_sessions(self, sessions, unresolved_scope_entries) -> int:
        from tools.process_registry import _WATCHER_ROUTE_KEYS

        recovered = []
        with self._lock:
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
        self._write_checkpoint(extra_entries=unresolved_scope_entries)
        for session in recovered:
            if session.sandbox_job:
                self._track_started(session, self._kubernetes_job_poller, f"proc-poller-{session.id}", checkpoint=False)
            elif session.output_log:
                self._track_started(session, self._log_reader_loop, f"proc-log-reader-{session.id}", checkpoint=False)
        return len(recovered)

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
                for field in ("task_id", "owner_task_id", "session_key", "handoff_note", "persist_on_release",
                              "watcher_interval", "notify_on_complete", "parent_session_id",
                              "watch_patterns", "heartbeat_seconds", "completion_output_chars",
                              *(f"watcher_{key}" for key in _WATCHER_ROUTE_KEYS)):
                    if field in old:
                        metadata[field] = old[field]
            yield ProcessSession(id=job.id, detached=True, pid_scope="sandbox",
                                 sandbox_job=job, sandbox_lifecycle=lifecycle, **metadata)
