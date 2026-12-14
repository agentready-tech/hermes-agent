"""A long-lived process INSIDE a terminal backend with both stdio pipes open.

``BaseEnvironment.execute`` is request/response: it captures output and returns. The desktop that
follows the terminal backend needs three things that are not: the RFB byte stream between the
Desktop pane and the sandbox's Xvnc, cua-driver's MCP-over-stdio server, and agent-browser
invocations whose daemon must outlive the call. All three are "spawn argv in the sandbox, keep
stdin/stdout as pipes". Each spawn-per-call backend has a local argv prefix that gives exactly that
(``docker exec -i``, ``kubectl exec -i``, ``ssh``, ``apptainer exec``); this module owns those prefixes.

SDK backends (modal, daytona, vercel) have no argv prefix: ``exec_prefix`` returns None there and
the desktop stays on the gateway host (or refuses, per ``bot_desktop.placement``).
"""
from __future__ import annotations

import os
import shlex
import socket
import subprocess
import threading
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
import time
from typing import Optional, Sequence

from tools.environments.base import BaseEnvironment

_exec_deadline = ContextVar("sandbox_exec_deadline", default=None)


@contextmanager
def exec_budget(seconds: float):
    deadline = time.monotonic() + seconds
    token = _exec_deadline.set(min(_exec_deadline.get() or deadline, deadline))
    try:
        yield
    finally:
        _exec_deadline.reset(token)


def remaining_exec_time(limit: float) -> float:
    deadline = _exec_deadline.get()
    if deadline is None:
        return limit
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise RuntimeError("The sandbox Desktop launch budget was exhausted")
    return min(remaining, limit)


def client_environment() -> dict[str, str]:
    """Keep the exec client's transport selection without exposing Hermes secrets.

    These values belong to the exec client on the gateway, never the remote tool's env.
    Dropping DOCKER_HOST would bypass a configured sandbox socket and use the default daemon.
    """
    keys = ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_API_VERSION",
            "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH", "SSH_AUTH_SOCK", "KUBECONFIG",
            "KUBERNETES_SERVICE_HOST", "KUBERNETES_SERVICE_PORT", "KUBERNETES_SERVICE_PORT_HTTPS",
            "AGENTSEE_EXTRA_ALLOWED_NAMESPACES")
    return {key: os.environ[key] for key in keys if key in os.environ}


def exec_prefix(env: BaseEnvironment, *, user: Optional[str] = None, interactive: bool = True,
                passive: bool = False) -> Optional[list[str]]:
    """Local argv that runs its remainder inside ``env``, or None for backends without one.

    ``user`` selects the sandbox-side account (Docker/Kubernetes; ssh runs as the configured login, apptainer as
    the caller). ``interactive`` keeps stdin open (``docker exec -i``); ssh and apptainer always do.
    """
    from tools.environments.docker import DockerEnvironment
    from tools.environments.firecracker import FirecrackerEnvironment
    from tools.environments.kubernetes import KubernetesEnvironment
    from tools.environments.singularity import SingularityEnvironment
    from tools.environments.ssh import SSHEnvironment

    if isinstance(env, KubernetesEnvironment):
        return env.exec_prefix(user=user, interactive=interactive, passive=passive)
    if isinstance(env, FirecrackerEnvironment):
        return env.exec_prefix(user=user, interactive=interactive)
    if isinstance(env, DockerEnvironment):
        container = getattr(env, "_container_id", None)
        if not container:
            return None
        argv = [env._docker_exe, "exec"]
        if interactive:
            argv.append("-i")
        if user:
            argv += ["-u", user]
        return argv + [container]
    if isinstance(env, SSHEnvironment):
        return env._build_ssh_command()
    if isinstance(env, SingularityEnvironment):
        if not getattr(env, "_instance_started", False):
            return None
        return [env.executable, "exec", f"instance://{env.instance_id}"]
    return None


def supports_streams(env: BaseEnvironment) -> bool:
    from tools.environments.firecracker import FirecrackerEnvironment

    return isinstance(env, FirecrackerEnvironment) or exec_prefix(env, interactive=True) is not None


def remote_argv(prefix: Sequence[str], argv: Sequence[str], *, env: Optional[dict] = None,
                shell_joined: bool = False) -> list[str]:
    """``prefix`` + a ``bash -c`` that exports ``env`` and execs ``argv``.

    The script is built once, then delivered the way the client needs it: argv-preserving clients (docker,
    apptainer) get ``["bash", "-c", script]``; ``shell_joined`` clients (OpenSSH joins the words after the host
    with spaces and the remote login shell splits them again) get the whole ``bash -c '<script>'`` as ONE
    quoted word, or the remote side runs ``bash -c export`` and hands the rest to the login shell
    (``SSHEnvironment.run_bash`` quotes for the same reason). Prefer :func:`remote_command`, which knows."""
    exports = " ".join(f"export {k}={shlex.quote(v)};" for k, v in (env or {}).items())
    script = f"{exports} exec {' '.join(shlex.quote(a) for a in argv)}"
    if shell_joined:
        return [*prefix, shlex.join(["bash", "-c", script])]
    return [*prefix, "bash", "-c", script]


def shell_joined(env: BaseEnvironment) -> bool:
    from tools.environments.ssh import SSHEnvironment
    return isinstance(env, SSHEnvironment)


def remote_command(env: BaseEnvironment, argv: Sequence[str], *, child_env: Optional[dict] = None,
                   user: Optional[str] = None, interactive: bool = True,
                   passive: bool = False) -> Optional[list[str]]:
    """Full local argv running ``argv`` inside ``env`` with ``child_env`` exported, quoted for that backend's
    client; None for a backend without an exec prefix."""
    prefix = exec_prefix(env, user=user, interactive=interactive, passive=passive)
    if prefix is None:
        return None
    return remote_argv(prefix, argv, env=child_env, shell_joined=shell_joined(env))


def open_stream(env: BaseEnvironment, argv: Sequence[str], *, child_env: Optional[dict] = None,
                user: Optional[str] = None, stderr=subprocess.DEVNULL, passive: bool = False) -> subprocess.Popen:
    """Spawn ``argv`` inside ``env`` with stdin and stdout as pipes (bytes). Raises ``RuntimeError`` for a
    backend that cannot host a stream."""
    command = remote_command(env, argv, child_env=child_env, user=user, interactive=True, passive=passive)
    if command is None:
        raise RuntimeError(f"{type(env).__name__} cannot host a long-lived stdio stream")
    return subprocess.Popen(  # windows-footgun: ok — the prefix is a Linux sandbox's client (docker/ssh/apptainer)
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr, close_fds=True)


def run_in(env: BaseEnvironment, argv: Sequence[str], *, child_env: Optional[dict] = None, user: Optional[str] = None,
           timeout: float = 30.0, stdin: Optional[bytes] = None, passive: bool = False) -> subprocess.CompletedProcess:
    """One short command inside ``env`` with captured bytes output (probes: ``command -v``, ``cat env``)."""
    from tools.environments.kubernetes import KubernetesEnvironment

    operation = env.operation() if isinstance(env, KubernetesEnvironment) and not passive else nullcontext()
    with operation:
        command = remote_command(env, argv, child_env=child_env, user=user,
                                 interactive=stdin is not None, passive=passive)
        if command is None:
            raise RuntimeError(f"{type(env).__name__} cannot exec argv")
        return subprocess.run(  # windows-footgun: ok — Linux sandbox client
            command, input=stdin, capture_output=True, timeout=remaining_exec_time(timeout), check=False)


def probe_in(env: BaseEnvironment, argv: Sequence[str], *, child_env: Optional[dict] = None,
             user: Optional[str] = None, timeout: float = 15.0,
             stdin: Optional[bytes] = None) -> subprocess.CompletedProcess:
    """Inspect the existing Firecracker generation without waking or keeping it alive."""
    from tools.environments.firecracker import FirecrackerEnvironment
    from tools.environments.kubernetes import KubernetesEnvironment

    if not isinstance(env, FirecrackerEnvironment):
        return run_in(env, argv, child_env=child_env, user=user, timeout=timeout, stdin=stdin,
                      passive=isinstance(env, KubernetesEnvironment) and bool(getattr(env, "lifecycle", None)))
    command = remote_argv(env.probe_prefix(user=user, interactive=stdin is not None), argv, env=child_env)
    return subprocess.run(command, input=stdin, capture_output=True, timeout=timeout, check=False)


# ── TCP port forwarding through the exec stream ──────────────────────────────────────────────────────
# A sandbox's loopback ports (Chromium's CDP endpoint, a dev server) are unreachable from the gateway host:
# Docker bridge / ssh remote / apptainer netns. Rather than teach every client a backend-specific tunnel
# (`docker port` needs a published port at create time; ssh -L is ssh-only), a local listener proxies each
# accepted connection over ONE exec stream running a tiny relay inside the sandbox — the same mechanism
# the Bot Screen's RFB relay uses, so it works on every backend that can exec.

_TCP_RELAY = (
    "import os,socket,sys,threading,time\n"
    "s=socket.create_connection((sys.argv[1],int(sys.argv[2])))\n"
    "grace=float(sys.argv[3]) if len(sys.argv)>3 else None\n"
    "def finish():\n"
    "  time.sleep(grace)\n"
    "  try: s.shutdown(socket.SHUT_RDWR)\n"
    "  except OSError: pass\n"
    "def up():\n"
    "  while True:\n"
    "    d=os.read(0,65536)\n"
    "    if not d: break\n"
    "    s.sendall(d)\n"
    "  try: s.shutdown(socket.SHUT_WR)\n"
    "  except OSError: return\n"
    "  if grace is not None: threading.Thread(target=finish,daemon=True).start()\n"
    "threading.Thread(target=up,daemon=True).start()\n"
    "try:\n"
    "  while True:\n"
    "    d=s.recv(65536)\n"
    "    if not d: break\n"
    "    os.write(1,d)\n"
    "except OSError: pass\n"
    "finally: s.close()\n"
)

_forwards: dict[tuple[int, str, int, Optional[float], Optional[str]], PortForward] = {}
_forwards_lock = threading.Lock()


class PortForward:
    """Local ``127.0.0.1:<local_port>`` whose connections land on ``remote_host:remote_port`` inside ``env``."""

    def __init__(self, env: BaseEnvironment, remote_host: str, remote_port: int, *, user: Optional[str],
                 close_grace: Optional[float] = None, passive_generation: Optional[str] = None):
        self.env, self.remote_host, self.remote_port, self.user = env, remote_host, remote_port, user
        self.close_grace = close_grace
        self.passive_generation = passive_generation
        self._server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server.bind(("127.0.0.1", 0))
        self._server.listen(16)
        self.local_port: int = self._server.getsockname()[1]
        self._closed = False
        threading.Thread(target=self._accept_loop, name=f"port-forward-{self.local_port}", daemon=True).start()

    def _accept_loop(self) -> None:
        while not self._closed:
            try:
                conn, _ = self._server.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        try:
            argv = ["python3", "-c", _TCP_RELAY, self.remote_host, str(self.remote_port)]
            if self.close_grace is not None:
                argv.append(str(self.close_grace))
            if self.passive_generation is None:
                proc = open_stream(self.env, argv, user=self.user)
            elif self.passive_generation.startswith("kubernetes:"):
                uid, _, container = self.passive_generation.split(":", 1)[1].partition("|")
                prefix = self.env.exec_prefix(user=self.user, passive=True, expected_uid=uid,
                                              expected_container=container)
                proc = subprocess.Popen(remote_argv(prefix, argv), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, close_fds=True)
            else:
                prefix = self.env.relay_prefix(self.passive_generation, user=self.user)
                proc = subprocess.Popen(remote_argv(prefix, argv), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, close_fds=True)
        except Exception:
            conn.close()
            return

        def to_remote() -> None:
            try:
                while True:
                    data = conn.recv(65536)
                    if not data:
                        break
                    proc.stdin.write(data)
                    proc.stdin.flush()
            except (OSError, ValueError):
                pass
            finally:
                try:
                    proc.stdin.close()
                except OSError:
                    pass

        threading.Thread(target=to_remote, daemon=True).start()
        try:
            while True:
                data = proc.stdout.read1(65536) if hasattr(proc.stdout, "read1") else proc.stdout.read(65536)
                if not data:
                    break
                conn.sendall(data)
        except OSError:
            pass
        finally:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            finally:
                conn.close()
                proc.kill()

    def close(self) -> None:
        self._closed = True
        try:
            self._server.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        finally:
            self._server.close()


def close_port_forwards(env: BaseEnvironment) -> None:
    """Release the listeners owned by a short-lived transport environment."""
    with _forwards_lock:
        owned = [_forwards.pop(key) for key in list(_forwards) if key[0] == id(env)]
    for forward in owned:
        forward.close()


def forward_port(env: BaseEnvironment, remote_port: int, *, remote_host: str = "127.0.0.1",
                 user: Optional[str] = None, close_grace: Optional[float] = None,
                 browser_cdp: bool = False) -> int:
    """Local port on 127.0.0.1 that reaches ``remote_host:remote_port`` inside ``env``; one listener per
    (env, host, port) is kept for the process lifetime (daemon threads, nothing to clean up)."""
    from tools.environments.firecracker import FirecrackerEnvironment
    from tools.environments.kubernetes import KubernetesEnvironment

    # Browser CDP connections are cached and may stay open beyond the last tool request.
    passive = None
    if browser_cdp and isinstance(env, FirecrackerEnvironment):
        passive = env.instance_id
        if not passive:
            raise RuntimeError("Cannot forward CDP for an inactive Firecracker generation")
    if isinstance(env, KubernetesEnvironment) and env.lifecycle and (
            browser_cdp or env._probe_only or env.lifecycle.recreates_pod):
        identity = env.kubernetes_identity
        passive = f"kubernetes:{identity['uid']}|{identity['container_id']}"
    key = (id(env), remote_host, int(remote_port), close_grace, passive)
    with _forwards_lock:
        if passive:
            for retired in [key for key in _forwards if key[0] == id(env) and key[4] and key[4] != passive]:
                _forwards.pop(retired).close()
        fwd = _forwards.get(key)
        if fwd is None or fwd._closed:
            fwd = _forwards[key] = PortForward(env, remote_host, int(remote_port), user=user,
                                               close_grace=close_grace, passive_generation=passive)
    return fwd.local_port
