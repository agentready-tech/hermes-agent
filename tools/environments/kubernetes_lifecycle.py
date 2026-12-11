"""Lifecycle of an enrolled AgentSee sandbox StatefulSet, shared across Hermes processes."""

from __future__ import annotations

from contextlib import contextmanager, ExitStack, nullcontext
from contextvars import ContextVar, copy_context
from dataclasses import asdict, dataclass, replace
import json
import logging
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
from threading import Lock
import time

from tools.environments.base import EnvironmentConnectionError
from tools.environments.remote_common import run_capture

# A cold sandbox may need to download and unpack its image before it is ready.
_START_TIMEOUT = 120.0
_STOP_TIMEOUT = 30.0
_REAP_TIMEOUT = 8.0
_RETRY_INTERVAL = 0.25
_DELETE_BACKOFF = 30.0
_deadline = ContextVar("sandbox_admission_deadline", default=None)
_admitted = ContextVar("sandbox_admitted_operation", default=None)
_idle_neutral = ContextVar("sandbox_idle_neutral", default=False)
logger = logging.getLogger(__name__)


def _api_timeout(limit: float) -> float:
    deadline = _deadline.get()
    return limit if deadline is None else max(0.001, min(limit, deadline - time.monotonic()))


def _admission_end(seconds: float) -> float:
    end = time.monotonic() + seconds
    outer = _deadline.get()
    return end if outer is None else min(end, outer)


@contextmanager
def sandbox_admission_budget():
    """Share one Ready deadline across preparation attempts for a command."""
    end = _admission_end(_START_TIMEOUT)
    token = _deadline.set(end)
    try:
        yield end
    finally:
        _deadline.reset(token)


@contextmanager
def idle_neutral_use():
    """Run sandbox operations that must not count as use for the idle timer.

    A scheduled check may wake the sandbox, but only real employee work keeps it running.
    """
    token = _idle_neutral.set(True)
    try:
        yield
    finally:
        _idle_neutral.reset(token)


def admitted_identity():
    """Identity bound to the current operation, available to generation-keyed clients."""
    from hermes_constants import get_hermes_home

    admission = _admitted.get()
    if admission and admission.root.parent == get_hermes_home():
        return admission.current()[0]
    return None


def detached_sandbox_context():
    """Keep the owning profile when starting a service that outlives this operation."""
    context = copy_context()
    context.run(_admitted.set, None)
    return context


class _Operation:
    def __init__(self, root, identity, fd):
        self.root, self.identity, self.fd = root, identity, fd
        self.lock = Lock()

    def current(self):
        if self.fd is None:
            raise EnvironmentConnectionError("The Kubernetes sandbox operation already ended")
        return self.identity, self.fd

    @contextmanager
    def child_fd(self):
        with self.lock:
            _, original = self.current()
            fd = os.dup(original)
        try:
            yield (fd,)
        finally:
            os.close(fd)

    def close(self):
        with self.lock:
            self.fd = None


@dataclass(frozen=True)
class IdleState:
    phase: str = "disarmed"
    uid: str = ""
    container_id: str = ""
    last_used_at: float = 0.0
    retry_at: float = 0.0
    accepted: bool = False
    version: int = 1

    def __post_init__(self):
        if (type(self.version) is not int or self.version != 1
                or self.phase not in {"disarmed", "armed", "replacing"}
                or not isinstance(self.uid, str) or not isinstance(self.container_id, str)
                or type(self.accepted) is not bool
                or any(type(value) not in (float, int) or not math.isfinite(value) or value < 0
                       for value in (self.last_used_at, self.retry_at))
                or (self.phase != "disarmed" and not (self.uid and self.container_id))
                or (self.accepted and self.phase != "replacing")):
            raise ValueError("Invalid Kubernetes sandbox idle state")


_DEFAULT_NS_LABEL_RE = re.compile(r"^[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?$")


def _extra_allowed_namespaces(explicit=None) -> frozenset[str]:
    if explicit is not None:
        raw_values = [explicit] if isinstance(explicit, str) else list(explicit)
    else:
        raw = os.environ.get("AGENTSEE_EXTRA_ALLOWED_NAMESPACES", "").strip()
        if not raw:
            return frozenset()
        if raw.startswith("["):
            parsed = json.loads(raw)
            if not isinstance(parsed, list):
                raise ValueError("AGENTSEE_EXTRA_ALLOWED_NAMESPACES JSON must be a list")
            raw_values = parsed
        else:
            raw_values = [part.strip() for part in raw.split(",") if part.strip()]
    allowed: set[str] = set()
    for ns in raw_values:
        if not isinstance(ns, str) or not _DEFAULT_NS_LABEL_RE.fullmatch(ns):
            raise ValueError(f"Invalid extra allowed namespace: {ns!r}")
        allowed.add(ns)
    return frozenset(allowed)


class SandboxLifecycle:
    def __init__(self, home: Path, executable: str, namespace: str, idle_seconds: int, *,
                 workload="sandbox", extra_allowed_namespaces=None):
        ident = re.fullmatch(r"env_([a-f0-9]{32})", home.name)
        extra = _extra_allowed_namespaces(extra_allowed_namespaces)
        if ident:
            owned_namespace = f"agentsee-a-{ident[1]}"
        elif (
            namespace in extra
            and _DEFAULT_NS_LABEL_RE.fullmatch(home.name)
            and namespace in (f"agentsee-{home.name}", home.name)
        ):
            owned_namespace = namespace
        else:
            owned_namespace = None
        if namespace != owned_namespace or workload not in {"sandbox", "agy-a", "agy-b"}:
            raise ValueError("On-demand Kubernetes sandbox must match the managed profile namespace")
        if idle_seconds < 0:
            raise ValueError("Kubernetes sandbox idle timeout must be non-negative")
        self.home = home
        self.executable = executable
        self.namespace = namespace
        self.idle_seconds = idle_seconds
        self.workload = workload
        self.pod = f"{workload}-0"
        self.container = "sandbox" if workload == "sandbox" else "agy"
        self.root = home / f"kubernetes-{workload}"
        self.activity = self.root / "activity"
        self.idle = self.root / "idle.json"
        self.scale_path = f"/apis/apps/v1/namespaces/{namespace}/statefulsets/{workload}/scale"
        self.pod_path = f"/api/v1/namespaces/{namespace}/pods/{self.pod}"

    @property
    def recreates_pod(self) -> bool:
        if not self.idle_seconds or self.workload != "sandbox":
            return False
        try:
            plan = json.loads((self.home / "base-plan.json").read_text(encoding="utf-8-sig"))
            return any(
                item.get("kind") == "RoleBinding"
                and item["metadata"].get("name") == "shared-hermes-sandbox"
                and item["metadata"].get("namespace") == self.namespace
                and item.get("roleRef") == {"apiGroup": "rbac.authorization.k8s.io",
                                            "kind": "ClusterRole", "name": "agentsee-sandbox-runtime"}
                for item in plan["items"]
            )
        except FileNotFoundError:
            # Legacy shared mounts can have an env_<id> name and a namespaced Role.
            return False
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            raise EnvironmentConnectionError("Cannot verify Kubernetes sandbox Job enrollment") from None

    def _read_idle(self) -> IdleState:
        try:
            data = self._read_private_json(self.idle, max_bytes=4096)
            if set(data) != set(IdleState.__dataclass_fields__):
                raise ValueError
            return IdleState(**data)
        except FileNotFoundError:
            return IdleState()
        except (OSError, ValueError, TypeError, OverflowError):
            raise EnvironmentConnectionError("Invalid Kubernetes sandbox idle state") from None

    def _read_private_json(self, path: Path, *, max_bytes: int):
        geteuid = getattr(os, "geteuid", None)
        if geteuid is None:
            raise EnvironmentConnectionError("Kubernetes sandbox lifecycle requires POSIX file locks")
        uid = geteuid()
        directory = self.root.lstat()
        if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != uid or directory.st_mode & 0o077:
            raise ValueError
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "r", encoding="utf-8-sig") as source:
            metadata = os.fstat(source.fileno())
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != uid
                    or metadata.st_mode & 0o077 or metadata.st_size > max_bytes):
                raise ValueError
            return json.load(source)

    def _write_idle(self, state: IdleState) -> None:
        self._write_private_json(self.idle, asdict(state))

    def _write_private_json(self, path: Path, value: dict) -> None:
        fd, temporary = tempfile.mkstemp(dir=self.root, prefix=".idle-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as sink:
                json.dump(value, sink)
                sink.flush()
                os.fsync(sink.fileno())
            os.replace(temporary, path)
            directory = os.open(self.root, os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            Path(temporary).unlink(missing_ok=True)

    @contextmanager
    def _lock(self, name: str, flags: int):
        geteuid = getattr(os, "geteuid", None)
        if geteuid is None:
            raise EnvironmentConnectionError("Kubernetes sandbox lifecycle requires POSIX file locks")
        import fcntl

        uid = geteuid()
        self.root.mkdir(mode=0o700, exist_ok=True)
        directory = self.root.lstat()
        if not stat.S_ISDIR(directory.st_mode) or directory.st_mode & 0o077 or directory.st_uid != uid:
            raise EnvironmentConnectionError("Unsafe Kubernetes sandbox lifecycle directory")
        fd = os.open(self.root / name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            metadata = os.fstat(fd)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != uid or metadata.st_mode & 0o077:
                raise EnvironmentConnectionError("Unsafe Kubernetes sandbox lifecycle lock")
            fcntl.flock(fd, flags)
            yield fd
        finally:
            os.close(fd)

    def _scale(self) -> tuple[int, str]:
        try:
            response = run_capture([self.executable, "get", "--raw", self.scale_path],
                                   timeout=_api_timeout(8), check=True)
            data = json.loads(response.stdout)
            spec = data["spec"]
            if not isinstance(spec, dict):
                raise ValueError("Invalid sandbox scale")
            # Kubernetes omits the zero-valued ScaleSpec.replicas field.
            replicas, version = spec.get("replicas", 0), data["metadata"]["resourceVersion"]
            if type(replicas) is not int or replicas not in (0, 1) or not isinstance(version, str) or not version:
                raise ValueError("Invalid sandbox scale")
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            raise EnvironmentConnectionError("Cannot read the managed Kubernetes sandbox scale") from None
        return replicas, version

    def _set_scale(self, replicas: int, version: str) -> None:
        spec = {"apiVersion": "autoscaling/v1", "kind": "Scale",
                "metadata": {"name": self.workload, "namespace": self.namespace, "resourceVersion": version},
                "spec": {"replicas": replicas}}
        try:
            subprocess.run([self.executable, "replace", "--raw", self.scale_path, "-f", "-"],
                           input=json.dumps(spec), text=True, capture_output=True, check=True, timeout=_api_timeout(8))
        except (OSError, subprocess.SubprocessError):
            raise EnvironmentConnectionError("Cannot change the managed Kubernetes sandbox scale") from None

    def _pod(self) -> dict:
        from tools.environments.kubernetes import read_pod

        return read_pod(self.executable, self.namespace, self.pod, missing_ok=True, timeout=_api_timeout(15))

    def identity(self) -> dict:
        """Verify that the current Pod can execute requests, without changing it."""
        pod = self._pod()
        identity = self._ready_identity(pod)
        if self.recreates_pod:
            state = self._read_idle()
            if state.phase == "replacing" and not self._is_replacement(state, identity):
                raise EnvironmentConnectionError("The Kubernetes sandbox is being replaced")
        return identity

    def _ready_identity(self, pod: dict) -> dict:
        from tools.environments.kubernetes import pod_identity

        if not any(condition.get("type") == "Ready" and condition.get("status") == "True"
                   for condition in pod.get("status", {}).get("conditions", ())):
            raise EnvironmentConnectionError("The Kubernetes sandbox is not ready")
        return pod_identity(pod, self.namespace, self.pod, self.container)

    @staticmethod
    def _is_replacement(state: IdleState, identity: dict) -> bool:
        return identity["uid"] != state.uid and identity["container_id"] != state.container_id

    def _owned_pod(self, pod: dict) -> bool:
        return any(owner.get("kind") == "StatefulSet" and owner.get("apiVersion") == "apps/v1"
                   and owner.get("name") == self.workload and owner.get("controller") is True
                   for owner in pod.get("metadata", {}).get("ownerReferences", ()))

    def _disarm(self, uid: str, container_id: str = "") -> None:
        from tools.bot_desktop import lease

        lease.release(profile_key=str(self.home), blocking=False)
        self._write_idle(IdleState(uid=uid, container_id=container_id))
        logger.info("Kubernetes sandbox generation reconciled (%s)", self.namespace)

    def _delete(self, state: IdleState) -> None:
        # Persist the attempt before talking to the API. A lost response is ambiguous.
        state = replace(state, retry_at=time.time() + _DELETE_BACKOFF)
        self._write_idle(state)
        body = {"apiVersion": "v1", "kind": "DeleteOptions", "preconditions": {"uid": state.uid}}
        try:
            response = subprocess.run([self.executable, "delete", "--raw", self.pod_path, "-f", "-"],
                                      input=json.dumps(body), text=True, capture_output=True,
                                      timeout=_api_timeout(8), check=False)
        except (OSError, subprocess.SubprocessError):
            logger.warning("Kubernetes sandbox DELETE outcome unknown (%s)", self.namespace)
            return
        if response.returncode == 0:
            self._write_idle(replace(state, accepted=True))
            logger.info("Kubernetes sandbox replacement accepted (%s)", self.namespace)
        elif "(Forbidden)" in response.stderr:
            try:
                current = self._ready_identity(self._pod())
            except EnvironmentConnectionError:
                return
            if current["uid"] == state.uid:
                self._write_idle(replace(state, phase="armed"))
            logger.warning("Kubernetes sandbox DELETE forbidden (%s)", self.namespace)
        else:
            logger.warning("Kubernetes sandbox DELETE needs reconciliation (%s)", self.namespace)

    def _replace_step(self, state: IdleState, pod: dict) -> dict | None:
        try:
            identity = self._ready_identity(pod)
        except EnvironmentConnectionError:
            return None
        if self._is_replacement(state, identity):
            self._disarm(identity["uid"], identity["container_id"])
            return identity
        if (identity["uid"] == state.uid and not state.accepted and time.time() >= state.retry_at
                and self._owned_pod(pod) and self._scale()[0] == 1):
            self._delete(state)
        return None

    def _arm(self, identity: dict) -> None:
        state = self._read_idle()
        retry_at = state.retry_at if state.uid == identity["uid"] else 0.0
        self._write_idle(IdleState("armed", identity["uid"], identity["container_id"], time.time(), retry_at))

    def _finish(self, identity: dict) -> None:
        import fcntl

        with self._lock("transition.lock", fcntl.LOCK_EX):
            state = self._read_idle()
            if (state.phase == "armed" and state.uid == identity["uid"]
                    and state.container_id == identity["container_id"]):
                self._write_idle(replace(state, last_used_at=time.time()))

    def current_admission(self):
        admission = _admitted.get()
        return admission.current() if admission and admission.root == self.root else None

    def child_exec_fds(self):
        admission = _admitted.get()
        return admission.child_fd() if admission and admission.root == self.root else nullcontext(())

    def record_activity(self, identity: dict, fd: int) -> bool:
        """Record use of a pinned generation-bound stream."""
        import fcntl
        from tools.environments.kubernetes_pins import retain_for_turn

        with self._lock("transition.lock", fcntl.LOCK_EX):
            state = self._read_idle()
            if (state.phase == "replacing" or (state.uid and state.uid != identity["uid"])
                    or (state.container_id and state.container_id != identity["container_id"])):
                return False
            # The exec pipe cannot move to a different container. The reaper checks
            # the API before deleting, and a newer admission already fenced this state.
            self._arm(identity)
            retain_for_turn(self, identity, fd)
            return True

    @contextmanager
    def pin_live_stream(self, uid: str, container_id: str):
        """Pin an open generation-bound exec pipe without an API round trip per frame.

        The pipe cannot move to another Pod. The shared flock excludes a new
        replacement, and the durable state fences one that already started.
        """
        import fcntl

        identity = {"uid": uid, "container_id": container_id}
        with ExitStack() as stack:
            with self._lock("transition.lock", fcntl.LOCK_EX):
                state = self._read_idle()
                if (state.phase == "replacing" or (state.uid and state.uid != uid)
                        or (state.container_id and state.container_id != container_id)):
                    raise EnvironmentConnectionError("The Kubernetes sandbox stream generation changed")
                fd = stack.enter_context(self._lock("active.lock", fcntl.LOCK_SH))
            yield identity, fd

    def exec_argv(self, argv: list[str], *, passive: bool, expected: str) -> list[str]:
        mode = "passive" if passive else "neutral" if _idle_neutral.get() else "active"
        return [sys.executable, "-m", "tools.environments.kubernetes_lifecycle", str(self.home),
                self.namespace, str(self.idle_seconds), mode, expected, *argv]

    def _admit_step(self, *, wake: bool, expected_uid: str | None) -> dict | None:
        state = self._read_idle()
        if state.phase == "replacing":
            if not wake or expected_uid:
                raise EnvironmentConnectionError("The Kubernetes sandbox is being replaced")
            try:
                pod = self._pod()
                if not pod:
                    replicas, version = self._scale()
                    if replicas == 0:
                        self._set_scale(1, version)
            except EnvironmentConnectionError:
                return None
            return self._replace_step(state, pod)
        try:
            replicas, version = self._scale()
        except EnvironmentConnectionError:
            if not wake:
                raise
            return None
        if replicas == 0:
            if not wake:
                raise EnvironmentConnectionError("The Kubernetes sandbox is stopping")
            if not self._pod():
                try:
                    self._set_scale(1, version)
                except EnvironmentConnectionError:
                    # The next read uses the latest resourceVersion after a race or lost response.
                    pass
            return None
        try:
            identity = self._ready_identity(self._pod())
        except EnvironmentConnectionError:
            if not wake:
                raise
            return None
        if expected_uid and identity["uid"] != expected_uid:
            raise EnvironmentConnectionError("The Kubernetes sandbox changed before the command")
        if state.uid and (identity["uid"] != state.uid or (
                state.container_id and identity["container_id"] != state.container_id)):
            self._disarm(identity["uid"], identity["container_id"])
        return identity

    def _admit(self, stack: ExitStack, *, wake: bool, expected_uid: str | None, arm: bool) -> tuple[dict, int]:
        import fcntl

        end = _admission_end(_START_TIMEOUT if wake else 2)
        token = _deadline.set(end)
        try:
            while time.monotonic() < end:
                try:
                    with self._lock("transition.lock", fcntl.LOCK_EX | fcntl.LOCK_NB):
                        identity = self._admit_step(wake=wake, expected_uid=expected_uid)
                        if identity is not None and time.monotonic() < end:
                            fd = stack.enter_context(self._lock("active.lock", fcntl.LOCK_SH))
                            if arm:
                                self._arm(identity)
                                from tools.environments.kubernetes_pins import retain_for_turn
                                retain_for_turn(self, identity, fd)
                            return identity, fd
                except BlockingIOError:
                    pass
                time.sleep(min(_RETRY_INTERVAL, max(0, end - time.monotonic())))
        finally:
            _deadline.reset(token)
        raise EnvironmentConnectionError(f"Kubernetes sandbox {self.namespace} did not become ready")

    def _wait_absent(self) -> None:
        deadline = _admission_end(_STOP_TIMEOUT)
        while self._pod():
            if time.monotonic() >= deadline:
                raise EnvironmentConnectionError("The previous Kubernetes sandbox is still stopping")
            time.sleep(min(_RETRY_INTERVAL, max(0, deadline - time.monotonic())))

    def _start_locked(self) -> dict:
        replicas, _ = self._scale()
        if replicas == 0:
            # A new request during downscale waits for the old Pod to disappear. Before then
            # a stale Ready response for the stable Pod name cannot identify its replacement.
            self._wait_absent()
            replicas, version = self._scale()
            if replicas == 0:
                self._set_scale(1, version)
        deadline = _admission_end(_START_TIMEOUT)
        while time.monotonic() < deadline:
            try:
                return self.identity()
            except EnvironmentConnectionError:
                time.sleep(min(_RETRY_INTERVAL, max(0, deadline - time.monotonic())))
        raise EnvironmentConnectionError("The Kubernetes sandbox did not become ready")

    @contextmanager
    def active(self, *, wake: bool = True, expected_uid: str | None = None, arm: bool = True,
               bind: bool = True):
        """Pin the sandbox while a real command is running, including in separate MCP processes."""
        import fcntl

        arm = arm and not _idle_neutral.get()
        if self.recreates_pod:
            with ExitStack() as stack:
                identity, fd = self._admit(stack, wake=wake, expected_uid=expected_uid, arm=arm)
                operation = _Operation(self.root, identity, fd) if bind else None
                token = _admitted.set(operation) if operation else None
                try:
                    yield identity, fd
                finally:
                    if token is not None:
                        operation.close()
                        _admitted.reset(token)
                    if arm:
                        self._finish(identity)
            return

        # The active flock is acquired under the transition flock. The reaper uses the
        # same ordering and cannot reserve a stopped Pod between admission and execution.
        with ExitStack() as stack:
            with self._lock("transition.lock", fcntl.LOCK_EX):
                if not wake and self._scale()[0] == 0:
                    raise EnvironmentConnectionError("The Kubernetes sandbox is stopping")
                identity = self._start_locked() if wake else self.identity()
                if expected_uid and identity["uid"] != expected_uid:
                    raise EnvironmentConnectionError("The Kubernetes sandbox changed before the command")
                fd = stack.enter_context(self._lock("active.lock", fcntl.LOCK_SH))
                self._record_use(arm)
            try:
                yield identity, fd
            finally:
                self._record_use(arm)

    def _record_use(self, arm: bool) -> None:
        if arm:
            self.activity.touch(mode=0o600)
        elif not self.activity.exists():
            # A sandbox woken only for an idle-neutral check is already past its idle deadline.
            # The file must exist: the reaper treats a missing one as "never started".
            self.activity.touch(mode=0o600)
            os.utime(self.activity, (0, 0))

    def stop_if_idle(self) -> bool:
        import fcntl
        from tools.bot_desktop import lease

        if not self.idle_seconds:
            return False
        if self.recreates_pod:
            return self._reap()
        try:
            if time.time() - self.activity.stat().st_mtime < self.idle_seconds:
                return False
            with self._lock("transition.lock", fcntl.LOCK_EX | fcntl.LOCK_NB):
                with self._lock("active.lock", fcntl.LOCK_EX | fcntl.LOCK_NB):
                    if self.workload != "sandbox":
                        if time.time() - self.activity.stat().st_mtime >= self.idle_seconds:
                            return self._stop_locked()
                        return False
                    path = lease._path(str(self.home))
                    with lease._locked(path, blocking=False):
                        current = lease._read(path)
                        deadline = lease._deadline(current)
                        if current.holder == lease.HUMAN and (deadline is None or deadline > time.time()):
                            return False
                        if not self._expired(path):
                            return False
                        return self._stop_locked()
        except (BlockingIOError, FileNotFoundError):
            return False

    def _reap(self) -> bool:
        import fcntl

        state = self._read_idle()
        if state.phase == "disarmed" or (state.phase == "armed" and not self._idle_expired(state)):
            return False
        flags = fcntl.LOCK_EX | fcntl.LOCK_NB
        token = _deadline.set(time.monotonic() + _REAP_TIMEOUT)
        try:
            with self._lock("transition.lock", flags), self._lock("active.lock", flags):
                return self._reap_locked()
        except BlockingIOError:
            return False
        finally:
            _deadline.reset(token)

    def _idle_expired(self, state: IdleState) -> bool:
        return time.time() >= max(state.last_used_at + self.idle_seconds, state.retry_at)

    def _reap_locked(self) -> bool:
        from tools.process_registry_kubernetes import reconcile_jobs

        state = self._read_idle()
        if (state.phase == "disarmed" or (state.phase == "armed" and not self._idle_expired(state))
                or self._scale()[0] != 1):
            return False
        pod = self._pod()
        if state.phase == "replacing":
            self._replace_step(state, pod)
            return False
        uid = pod.get("metadata", {}).get("uid")
        if uid and uid != state.uid:
            self._disarm(uid)
            return False
        try:
            current = self._ready_identity(pod)
        except EnvironmentConnectionError:
            return False
        if current["container_id"] != state.container_id:
            self._disarm(current["uid"], current["container_id"])
            return False
        busy, completed = reconcile_jobs(self, current)
        if completed:
            state = replace(state, last_used_at=time.time())
            self._write_idle(state)
            for path in completed:
                path.unlink(missing_ok=True)
        if busy or not self._owned_pod(pod) or not self._idle_expired(state):
            return False
        state = replace(state, phase="replacing", container_id=current["container_id"])
        self._write_idle(state)
        self._delete(state)
        return self._read_idle().accepted

    def _stop_locked(self) -> bool:
        replicas, version = self._scale()
        if replicas:
            self._set_scale(0, version)
        self.activity.unlink(missing_ok=True)
        return bool(replicas)

    def _expired(self, lease_path: Path) -> bool:
        last_use = self.activity.stat().st_mtime
        for path in (self.home / "bot-desktop" / "activity", lease_path):
            try:
                last_use = max(last_use, path.stat().st_mtime)
            except FileNotFoundError:
                pass
        return time.time() - last_use >= self.idle_seconds


def stop_profile_sandbox_if_idle() -> None:
    """Called once per served profile by existing gateway housekeeping."""
    from hermes_constants import get_hermes_home
    from hermes_platform.resolver import locate_command
    from tools.terminal_tool import _get_env_config

    home = get_hermes_home()
    root = home / "kubernetes-sandbox"
    if not (root / "idle.json").exists() and not (root / "activity").exists():
        return
    config = _get_env_config()
    if (config["env_type"] != "kubernetes" or not config["kubernetes_idle_seconds"]
            or (config["kubernetes_pod"], config["kubernetes_container"]) != ("sandbox-0", "sandbox")):
        return
    executable = locate_command("kubectl").command
    if executable:
        SandboxLifecycle(home, executable[0], config["kubernetes_namespace"],
                         config["kubernetes_idle_seconds"]).stop_if_idle()


def main() -> int:
    """Run an operator-generated kubectl exec argv under a cross-process activity lease."""
    home, namespace, idle, mode, expected_uid, executable, *arguments = sys.argv[1:]
    lifecycle = SandboxLifecycle(Path(home), executable, namespace, int(idle))
    try:
        expected_uid, _, expected_container = expected_uid.partition("|")
        if mode == "passive":
            identity = lifecycle.identity()
            if identity["uid"] != expected_uid or (expected_container and identity["container_id"] != expected_container):
                raise EnvironmentConnectionError("The Kubernetes sandbox changed before the probe")
            os.execv(executable, [executable, *arguments])
        with lifecycle.active(expected_uid=expected_uid or None, wake=not expected_uid,
                              arm=mode != "neutral") as (identity, fd):
            if expected_container and identity["container_id"] != expected_container:
                raise EnvironmentConnectionError("The Kubernetes sandbox container changed before the command")
            # The exec client inherits the lease, so killing a wrapper can't retire
            # the Pod while that client is still running.
            return subprocess.run(  # health: allow HX006 -- the terminal or stream caller owns the command deadline
                [executable, *arguments], pass_fds=(fd,), check=False).returncode
    except (EnvironmentConnectionError, OSError) as error:
        print(str(error) if isinstance(error, EnvironmentConnectionError) else "Kubernetes sandbox exec failed",
              file=sys.stderr)
        return 125


if __name__ == "__main__":
    raise SystemExit(main())
