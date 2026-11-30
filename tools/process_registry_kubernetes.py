"""Detached sandbox job polling and durable ownership for managed Kubernetes Pods."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
import shlex
import subprocess
import time
from typing import Any, TYPE_CHECKING

from agent.redact import redact_sensitive_text
from tools.environments.base import EnvironmentConnectionError

if TYPE_CHECKING:
    from tools.process_registry import ProcessSession

_SUPERVISOR_REGISTRATION_SECONDS = 5

# The supervisor registers itself before invoking the user's command. A reaper
# checking an ambiguous spawn can close the same token under the same lock.
_REMOTE = """
import fcntl, json, os, signal, subprocess, sys
from pathlib import Path

def stamp(pid):
    try:
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        return fields[19] if fields[0] != 'Z' else None
    except FileNotFoundError:
        return None

mode, prefix, *args = sys.argv[1:]
path = Path(prefix)
record = path.with_suffix('.pid')
closed = path.with_suffix('.closed')
exit_record = path.with_suffix('.exit')
if mode == 'launch':
    with path.with_suffix('.log').open('ab') as log:
        subprocess.Popen([sys.executable, '-c', args[0], 'supervise', prefix, args[1]],
                         start_new_session=True, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
    sys.exit(0)

with path.with_suffix('.lock').open('a') as guard:
    fcntl.flock(guard, fcntl.LOCK_EX)
    if mode == 'supervise':
        if closed.exists() or record.exists():
            sys.exit(0)
        pid = os.getpid()
        signal.signal(signal.SIGTERM, lambda *_: os.killpg(pid, signal.SIGKILL))
        temporary = record.with_suffix('.registering')
        temporary.write_text(json.dumps([pid, stamp(pid)]))
        temporary.replace(record)
    else:
        live = False
        pid = None
        if record.exists():
            pid, expected = json.loads(record.read_text())
            live = expected is not None and stamp(pid) == expected
        if mode == 'kill' and live:
            try:
                fd = os.pidfd_open(pid)
            except ProcessLookupError:
                live = False
            else:
                try:
                    if stamp(pid) == expected:
                        signal.pidfd_send_signal(fd, signal.SIGTERM)
                except ProcessLookupError:
                    live = False
                finally:
                    os.close(fd)
        if (mode == 'reconcile' and not live) or mode == 'kill':
            closed.touch()
        print(json.dumps({'running': live, 'pid': pid,
                          'pending': pid is None and not closed.exists(),
                          'code': int(exit_record.read_text()) if exit_record.exists() else -1}))
        sys.exit(0)

result = subprocess.run(['bash', '-lc', args[0]])
temporary = exit_record.with_suffix('.exiting')
temporary.write_text(str(result.returncode))
temporary.replace(exit_record)
"""


@dataclass(frozen=True)
class SandboxJob:
    id: str
    uid: str
    container_id: str
    prefix: str
    session: dict

    @property
    def path(self):
        return f"job-{self.id}.json"

    def probe(self, lifecycle, mode):
        from tools.environments.kubernetes_lifecycle import _api_timeout

        argv = self._exec_argv(lifecycle)
        result = subprocess.run([*argv, "python3", "-c", _REMOTE, mode, self.prefix],
                                capture_output=True, encoding="utf-8",
                                timeout=_api_timeout(5), check=False)
        if result.returncode:
            raise EnvironmentConnectionError("The Kubernetes background job could not be verified")
        return json.loads(result.stdout)

    def output(self, lifecycle, command):
        argv = self._exec_argv(lifecycle)
        result = subprocess.run([*argv, "bash", "-c", command], capture_output=True,
                                encoding="utf-8", errors="replace", timeout=10, check=False)
        return result.stdout if result.returncode == 0 else ""

    def matches(self, identity):
        return (self.uid, self.container_id) == (identity["uid"], identity["container_id"])

    def _exec_argv(self, lifecycle):
        argv = [lifecycle.executable, "--namespace", lifecycle.namespace, "exec",
                lifecycle.pod, "--container", lifecycle.container, "--"]
        return lifecycle.exec_argv(argv, passive=True, expected=f"{self.uid}|{self.container_id}")

    def settle(self, lifecycle):
        import fcntl
        from dataclasses import replace
        import time

        with lifecycle._lock("transition.lock", fcntl.LOCK_EX):
            path = lifecycle.root / self.path
            if not path.exists():
                return
            state = lifecycle._read_idle()
            if state.phase == "armed" and (state.uid, state.container_id) == (self.uid, self.container_id):
                lifecycle._write_idle(replace(state, last_used_at=time.time()))
            path.unlink()


def jobs(lifecycle):
    for path in lifecycle.root.glob("job-proc_*.json"):
        try:
            job = SandboxJob(**lifecycle._read_private_json(path, max_bytes=65536))
            if (not re.fullmatch(r"proc_[a-f0-9]{12}", job.id) or path.name != job.path
                    or not job.uid or not job.container_id or not isinstance(job.session, dict)
                    or job.prefix != f"/tmp/hermes_bg_{job.id}"):  # no-tmp: ok — sandbox-side process record
                raise ValueError
        except FileNotFoundError:
            continue
        except (OSError, ValueError, TypeError):
            raise EnvironmentConnectionError("Invalid Kubernetes background job record") from None
        yield job


def reconcile_jobs(lifecycle, identity):
    """Return busy and completed records under transition and exclusive active locks."""
    completed = []
    for job in jobs(lifecycle):
        if not job.matches(identity):
            (lifecycle.root / job.path).unlink(missing_ok=True)
            continue
        try:
            if job.probe(lifecycle, "reconcile")["running"]:
                return True, completed
        except (OSError, ValueError, KeyError, subprocess.SubprocessError, EnvironmentConnectionError):
            return True, completed
        completed.append(lifecycle.root / job.path)
    return False, completed


def launch(session, env, command, prefix, timeout):
    lifecycle = env.lifecycle
    with env.operation():
        identity = env.kubernetes_identity
        metadata = {field: getattr(session, field) for field in (
            "task_id", "owner_task_id", "session_key", "cwd", "started_at",
            "persist_on_release", "parent_session_id")}
        metadata["command"] = redact_sensitive_text(command, code_file=True)
        job = SandboxJob(session.id, identity["uid"], identity["container_id"], prefix, metadata)
        lifecycle._write_private_json(lifecycle.root / job.path, asdict(job))
        session.sandbox_job = job
        session.sandbox_lifecycle = lifecycle
        # The intent survives timeout, worker death and failure to capture the remote PID.
        result = env.execute(shlex.join(["python3", "-c", _REMOTE, "launch", prefix, _REMOTE, command]),
                             cwd=session.cwd or "", timeout=timeout, rewrite_compound_background=False)
        try:
            mode = "reconcile" if result.get("returncode") != 0 else "poll"
            status = job.probe(lifecycle, mode)
            session.pid = status["pid"]
            if mode == "reconcile" and not status["pending"] and session.pid is None:
                job.settle(lifecycle)
                session.mark_exited(result.get("returncode") or -1, "failed_start", "failed_start")
                session.output_buffer = "The Kubernetes background supervisor could not start"
        except (OSError, ValueError, KeyError, subprocess.SubprocessError, EnvironmentConnectionError):
            pass
    return job


class ProcessSandboxMixin:
    def _spawn_kubernetes_job(self, session, env, log_path, timeout):
        try:
            launch(session, env, session.command, log_path.removesuffix(".log"), timeout)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            if session.sandbox_job is None:
                session.mark_exited(-1, "failed_start", "failed_start")
                session.output_buffer = "The Kubernetes background command could not be admitted"
                return session
        if session.exited:
            return session
        self._track_started(session, self._kubernetes_job_poller, f"proc-poller-{session.id}")
        return session

    def _kubernetes_job_poller(self, session):
        job, lifecycle = session.sandbox_job, session.sandbox_lifecycle
        registration_deadline = time.monotonic() + _SUPERVISOR_REGISTRATION_SECONDS
        offset = 0
        while not session.exited:
            time.sleep(2)
            try:
                pod = lifecycle._pod()
                if pod and pod.get("metadata", {}).get("uid") != job.uid:
                    self._finish_exited(session, -1, reason="lost", source="backend_lost")
                    return
                if not job.matches(lifecycle._ready_identity(pod)):
                    self._finish_exited(session, -1, reason="lost", source="backend_lost")
                    return
                mode = ("reconcile" if session.pid is None
                        and time.monotonic() >= registration_deadline else "poll")
                status = job.probe(lifecycle, mode)
                session.pid = status["pid"]
                if session.pid is None and not status["pending"]:
                    job.settle(lifecycle)
                    self._finish_exited(session, status["code"], reason="failed_start", source="failed_start")
                    return
                raw = job.output(lifecycle, self._log_delta_command(shlex.quote(job.prefix + ".log"), offset))
                header, _, delta = raw.partition("\n")
                if header:
                    offset = int(header.split()[0])
                    if delta:
                        self._ingest_output(session, delta, unless_exited=True)
                if not status["pending"] and not status["running"]:
                    job.settle(lifecycle)
                    self._finish_exited(session, status["code"])
                    return
            except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError):
                # An unavailable API does not prove that the job finished.
                continue

    def _env_poller_loop(self, session: ProcessSession, env: Any, log_path: str, pid_path: str, exit_path: str):
        """Background thread: poll a sandbox log file for non-local backends."""
        q = shlex.quote
        # Byte offset already read from the log (bytes, not chars: the shell counts bytes).
        prev_output_bytes = 0
        while not session.exited:
            time.sleep(2)
            try:
                # Read only the bytes written since the last poll.
                raw = env.execute(self._log_delta_command(q(log_path), prev_output_bytes),
                                  timeout=10).get("output", "")
                header, _, delta = raw.partition("\n")
                try:
                    size_str, offset_str = header.split()
                    new_size = int(size_str)
                    used_offset = int(offset_str)
                except ValueError:
                    # No usable header (command failed, shell missing a tool): skip this
                    # poll rather than act on a half-read value.
                    new_size = None
                    used_offset = None
                    delta = ""
                if new_size is not None:
                    if used_offset < prev_output_bytes:
                        # Log rotated/truncated: what we hold no longer lines up. Restart.
                        with session._lock:
                            if session.exited:
                                return
                            session.output_buffer = ""
                    prev_output_bytes = new_size
                if delta:
                    # A kill that landed after this fetch already published its output
                    # snapshot: leave the output as the kill reported it (as the PTY reader does).
                    with session._lock:
                        if session.exited:
                            return
                        session.output_buffer += delta
                        if len(session.output_buffer) > session.max_output_chars:
                            session.output_buffer = session.output_buffer[-session.max_output_chars:]
                    self._check_watch_patterns(session, delta)
                    self._emit_output(session, delta)

                check = env.execute(
                    f"kill -0 \"$(cat {q(pid_path)} 2>/dev/null)\" 2>/dev/null; echo $?", timeout=5)
                check_output = check.get("output", "").strip()
                if check_output and check_output.splitlines()[-1].strip() != "0":
                    # Exited -- read the exit code captured by the wrapper shell.
                    exit_str = env.execute(f"cat {q(exit_path)} 2>/dev/null", timeout=5).get("output", "").strip()
                    try:
                        exit_code = int(exit_str.splitlines()[-1].strip())
                    except (ValueError, IndexError):
                        exit_code = -1
                    self._finish_exited(session, exit_code)
                    return
            except Exception:
                # Environment might be gone (sandbox reaped, etc.). A kill that already
                # settled the session keeps its result.
                self._finish_exited(session, -1, reason="lost", source="backend_lost")
                return
