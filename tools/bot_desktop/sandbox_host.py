"""Bot Desktop hosted INSIDE the configured terminal backend (docker / ssh / singularity).

Same launcher, same lease, same pane: only WHERE Xvnc + Xfce run changes. ``runtime`` decides between the
gateway host and this module via ``placement()``; callers keep using ``runtime.start/stop/status/desktop_env``.

Layout inside the sandbox, under ``<sandbox tmp>/hermes-bot-desktop/<profile>/``: ``launcher.sh`` (copied in
at start), ``env`` (published DISPLAY/XAUTHORITY/DBUS), ``rfb.sock`` (Xvnc's unix socket), ``launcher.pid``.
Host-side state under ``<HERMES_HOME>/bot-desktop/``: ``sandbox.json`` = ``{"env_key": ..., "display": ...}``
so status() knows which terminal environment owns the screen without re-deriving it.

The Desktop pane never sees a socket path: ``open_rfb_stream()`` returns a Popen whose stdin/stdout ARE the
RFB byte stream, relayed by a 15-line Python script inside the sandbox (python3 is in every sandbox image;
socat is not). cua-driver runs the same way: ``cua_mcp_argv()`` is the docker/ssh prefix + ``cua-driver mcp``.
"""
from __future__ import annotations

import base64
import json
import logging
import math
import shlex
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, Optional

from hermes_constants import get_hermes_home
from tools.environments import streams

logger = logging.getLogger(__name__)

_NATIVE_LAUNCH_SEED = '''import json, os, pathlib, sys, tempfile
root = pathlib.Path(sys.argv[1])
root.mkdir(mode=0o700, parents=True, exist_ok=True)
for name, source in json.load(sys.stdin).items():
    target = root / name
    if target.is_file() and target.read_text(encoding='utf-8-sig') == source:
        continue
    descriptor, temporary = tempfile.mkstemp(prefix='.' + name, dir=root)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as output:
            output.write(source)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, target)
    finally:
        pathlib.Path(temporary).unlink(missing_ok=True)
'''

# The user desktop processes run as inside the sandbox image. nikolaik (and hermes-sandbox:desktop on top of
# it) ships uid 1000 `pn`; a root Xvnc/Chromium/cua-driver is the wrong shape (Chromium refuses the sandbox,
# AT-SPI wants a user session). Kubernetes and Firecracker require this account.
DESKTOP_USER = "pn"
_REQUIRED = ("Xvnc", "xfwm4", "xfce4-panel", "xfdesktop", "xfsettingsd", "dbus-run-session", "xauth", "xdpyinfo", "xprop")
SANDBOX_IMAGE_HINT = "nousresearch/hermes-sandbox:desktop"

_RELAY = (
    "import os,socket,sys,threading\n"
    "s=socket.socket(socket.AF_UNIX);s.connect(sys.argv[1])\n"
    "def up():\n"
    "  while True:\n"
    "    d=os.read(0,65536)\n"
    "    if not d: break\n"
    "    s.sendall(d)\n"
    "  s.shutdown(socket.SHUT_WR)\n"
    "threading.Thread(target=up,daemon=True).start()\n"
    "while True:\n"
    "  d=s.recv(65536)\n"
    "  if not d: break\n"
    "  os.write(1,d)\n"
)


def _marker() -> Path:
    return get_hermes_home() / "bot-desktop" / "sandbox.json"


def _read_marker() -> dict[str, Any]:
    try:
        return json.loads(_marker().read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}


def _owner_identity(env: Any) -> dict[str, Any]:
    """What the marker records about the sandbox hosting the screen, so a restarted gateway (empty terminal
    registry) can tell a still-running sandbox from one that was removed."""
    ident: dict[str, Any] = {"backend": type(env).__name__}
    kubernetes = getattr(env, "kubernetes_identity", None)
    if kubernetes:
        ident["kubernetes"] = dict(kubernetes)
    firecracker = getattr(env, "firecracker_identity", None)
    if firecracker:
        ident["firecracker"] = firecracker
    container = getattr(env, "_container_id", None)
    if container:
        ident["container"] = container
        ident["docker"] = getattr(env, "_docker_exe", "docker")
    return ident


_ALIVE_CACHE: dict[str, tuple[float, bool]] = {}


def marker_sandbox_alive(marker: dict[str, Any]) -> bool:
    """Whether the sandbox a marker names still exists. Docker: ``docker inspect`` on the recorded container
    (cached a few seconds; this sits on the browser's per-command path). Other backends (ssh host, apptainer
    instance) cannot be probed from here without their environment object: the re-attach's own
    ``published_env`` probe decides, so they read as alive."""
    if marker.get("firecracker"):
        from tools.environments.firecracker import marker_alive
        return marker_alive(marker["firecracker"])
    if marker.get("kubernetes"):
        from tools.environments.kubernetes import marker_alive
        identity = marker["kubernetes"]
        key = "kubernetes:" + json.dumps(identity, sort_keys=True)
        cached = _ALIVE_CACHE.get(key)
        if cached and time.monotonic() - cached[0] < 5:
            return cached[1]
        alive = marker_alive(identity)
        _ALIVE_CACHE[key] = (time.monotonic(), alive)
        return alive
    container = marker.get("container")
    if not container:
        return True
    now = time.monotonic()
    cached = _ALIVE_CACHE.get(container)
    if cached and now - cached[0] < 5.0:
        return cached[1]
    try:
        proc = subprocess.run([marker.get("docker") or "docker", "inspect", "-f", "{{.State.Running}}", container],
                              capture_output=True, text=True, timeout=15, check=False, stdin=subprocess.DEVNULL)
        alive = proc.returncode == 0 and proc.stdout.strip() == "true"
    except (OSError, subprocess.TimeoutExpired):
        alive = False
    _ALIVE_CACHE[container] = (now, alive)
    return alive


def _remote_dir(env: Any, profile: str) -> str:
    return f"{env.get_temp_dir().rstrip('/')}/hermes-bot-desktop/{profile}"


def desktop_home(env: Any) -> str:
    """``$HOME`` of the user the desktop and the browser run as inside ``env`` (cached on the env). This
    is where state that must outlive a container stop goes: ``/tmp`` in the Docker backend is a 512 MB
    tmpfs that is emptied on every stop and shared with the sandbox's scratch, so a browser profile
    (logins, cookies) there would vanish and grow into that cap."""
    cached = getattr(env, "_bd_desktop_home", None)
    if cached:
        return cached
    proc = streams.probe_in(env, ["bash", "-c", 'printf %s "$HOME"'], user=_user_for(env), timeout=15)
    home = proc.stdout.decode("utf-8", "replace").strip() if proc.returncode == 0 else ""
    if not home or not home.startswith("/"):
        home = f"/home/{DESKTOP_USER}" if _user_for(env) else "/root"
    env._bd_desktop_home = home
    return home


def browser_profile_dir(env: Any) -> str:
    """The ONE ``--user-data-dir`` the agent's agent-browser and the dock's Browser icon share inside the
    sandbox (same rule as the host: two profiles would mean the human logs into a jar the bot never sees)."""
    return f"{desktop_home(env).rstrip('/')}/.hermes/bot-desktop/browser-profile"


def desktop_config_dir(env: Any, profile: str) -> str:
    """Xfce preferences belong to the mounted desktop home; sockets and PIDs stay in scratch."""
    return f"{desktop_home(env).rstrip('/')}/.hermes/bot-desktop/config/{profile}"


def browser_instance_endpoint(env: Any, *, exclude_session: Optional[str] = None):
    """Run the same admission probe where the profile and process namespace actually live."""
    from tools.bot_desktop import browser_instance
    program = Path(browser_instance.__file__).read_text(encoding='utf-8-sig')
    proc = streams.run_in(env, ["python3", "-c", program, browser_profile_dir(env),
                                exclude_session or ""], user=_user_for(env), timeout=15)
    try:
        result = json.loads(proc.stdout) if proc.returncode == 0 else {}
    except (ValueError, TypeError):
        result = {}
    return browser_instance.admitted_endpoint(result if isinstance(result, dict) else {})


def browser_launch_path(env: Any) -> str:
    """Seed the versioned native launch helper beside the existing desktop helpers."""
    import hashlib
    from tools.bot_desktop import browser_instance, browser_launch
    sources = {Path(module.__file__).name: Path(module.__file__).read_text(encoding='utf-8-sig')
               for module in (browser_instance, browser_launch)}
    digest = hashlib.sha256(json.dumps(sources, sort_keys=True).encode()).hexdigest()
    target = f"{desktop_home(env).rstrip('/')}/.hermes/bot-desktop/browser-launch/{digest}"
    if getattr(env, '_bd_native_launch', None) == target:
        return target + '/browser_launch.py'
    result = streams.run_in(env, ['python3', '-c', _NATIVE_LAUNCH_SEED, target], stdin=json.dumps(sources).encode(),
                            user=_user_for(env), timeout=15)
    if result.returncode:
        raise RuntimeError('Could not seed the native desktop browser launcher')
    env._bd_native_launch = target
    return target + '/browser_launch.py'


def ensure_browser_endpoint(env: Any, *, exclude_session: Optional[str] = None, timeout: float = 20,
                            startup_window: bool = True):
    """Allocate and launch as the browser owner inside its actual sandbox namespace."""
    from tools.bot_desktop import browser, browser_instance, runtime
    from tools.bot_desktop.browser_memory_guard import executable as guarded_executable
    exe = chromium_executable(env)
    if not exe:
        raise browser_instance.ProfileUnavailable('unknown')
    exe = guarded_executable(env, exe)
    argv = browser.dock_argv(exe, browser_profile_dir(env), sandbox_bypass=chromium_sandbox_bypass(env))
    if not startup_window:
        argv.append('--no-startup-window')
    request = json.dumps({'argv': argv, 'exclude_session': exclude_session,
                          'timeout': browser_instance.launch_wait_budget(timeout)}).encode()
    result = streams.run_in(env, ['python3', browser_launch_path(env)], stdin=request,
                            child_env=runtime.published_env(), user=_user_for(env), timeout=timeout)
    return browser_instance.launch_result_endpoint(result)


def open_google(env: Any, *, launch_helper: Optional[str] = None) -> bool:
    """Use the existing owned sandbox launcher, executable, pressure gate and persistent profile."""
    from tools.bot_desktop import browser, browser_instance, runtime
    from tools.bot_desktop.browser_memory_guard import before_tool, executable as guarded_executable
    exe = chromium_executable(env)
    if not exe:
        raise browser_instance.ProfileUnavailable('unknown')
    before_tool(env)
    argv = browser.dock_argv(guarded_executable(env, exe), browser_profile_dir(env),
                            sandbox_bypass=chromium_sandbox_bypass(env))
    if launch_helper is not None:
        from tools.bot_desktop.browser_window import isolated_command, desktop_environment, _HELPER_ROOT
        if launch_helper != _HELPER_ROOT+'/browser_launch.py':
            raise RuntimeError('The own immutable browser launcher is unavailable')
        command = isolated_command('browser_launch',desktop_environment(env))
        child = {}
    else:
        command = ['python3', browser_launch_path(env)]
        child = runtime.published_env()
    result = streams.run_in(env, command,
        stdin=json.dumps({'argv': argv, 'open_google': True}).encode(),
        child_env=child, user=_user_for(env), timeout=30)
    value = json.loads(result.stdout) if result.returncode == 0 else {}
    return value.get('opened') is True


def chromium_sandbox_bypass(env: Any) -> bool:
    """Desktop Docker supports Chromium's own sandbox; retain other backends' existing policy."""
    return not getattr(env, "chromium_sandbox_enabled", False)


_CHROMIUM_PROBE = (
    'for d in "${PLAYWRIGHT_BROWSERS_PATH:-}" /opt/playwright "$HOME/.cache/ms-playwright"; do'
    ' [ -n "$d" ] || continue;'
    ' for c in "$d"/chromium-*/chrome-linux/chrome "$d"/chromium-*/chrome-linux64/chrome; do'
    ' [ -x "$c" ] && { printf %s "$c"; exit 0; }; done; done; exit 1'
)


def chromium_executable(env: Any) -> Optional[str]:
    """Path of the Playwright Chromium agent-browser uses inside ``env`` (the dock's Browser icon must run
    the same binary). Kubernetes requires a working browser before desktop launch."""
    from tools.environments.kubernetes import KubernetesEnvironment

    cached = getattr(env, "_bd_chromium", "unset")
    if cached != "unset":
        return cached
    argv = ["bash", "-c", 'printf "%s\\n" "$HOME"; ' + _CHROMIUM_PROBE]
    user = _user_for(env)
    proc = streams.run_in(env, argv, user=user, timeout=20)
    # The shell prints HOME before searching. Retry only a failed exec with no
    # output, within the existing launch budget, never the browser launch itself.
    if isinstance(env, KubernetesEnvironment) and proc.returncode and not proc.stdout:
        proc = streams.run_in(env, argv, user=user, timeout=5)
    home, _, exe = proc.stdout.decode("utf-8", "replace").partition("\n")
    if isinstance(env, KubernetesEnvironment) and (
        proc.returncode or home != f"/home/{DESKTOP_USER}" or not exe.strip()
    ):
        raise RuntimeError(f"Could not verify Chromium as {DESKTOP_USER} in the Kubernetes sandbox")
    if home.startswith("/"):
        env._bd_desktop_home = home
    env._bd_chromium = (exe.strip() or None) if proc.returncode == 0 else None
    return env._bd_chromium


_GRAB_SCRIPT = """
import io, sys
from PIL import ImageGrab
img = ImageGrab.grab(xdisplay=sys.argv[1])
img.thumbnail((int(sys.argv[2]), int(sys.argv[3])))
buf = io.BytesIO()
img.convert("RGB").save(buf, "JPEG", quality=int(sys.argv[4]), optimize=True)
sys.stdout.buffer.write(buf.getvalue())
"""


def grab_jpeg(env: Any, published: dict[str, str], max_size: tuple[int, int], quality: int) -> Optional[bytes]:
    """One JPEG of the sandbox screen, grabbed INSIDE the sandbox (the X socket and its cookie live there).
    Needs Pillow in the image (the published desktop image ships it); None when the grab fails."""
    display = published.get("DISPLAY")
    if not display:
        return None
    child_env = {k: v for k, v in published.items() if k in ("DISPLAY", "XAUTHORITY")}
    try:
        proc = streams.probe_in(env, ["python3", "-c", _GRAB_SCRIPT, display, str(max_size[0]), str(max_size[1]),
                                    str(quality)], child_env=child_env, user=_user_for(env), timeout=20)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("sandbox screen grab failed: %s", exc)
        return None
    if proc.returncode != 0 or not proc.stdout.startswith(b"\xff\xd8"):
        logger.debug("sandbox screen grab failed: %s", proc.stderr.decode("utf-8", "replace")[-300:])
        return None
    return proc.stdout


def _user_for(env: Any) -> Optional[str]:
    """Fixed account on managed images. Only probe backends with optional desktop users."""
    from tools.environments.firecracker import FirecrackerEnvironment
    from tools.environments.kubernetes import KubernetesEnvironment

    if isinstance(env, (FirecrackerEnvironment, KubernetesEnvironment)):
        return DESKTOP_USER
    cached = getattr(env, "_bd_desktop_user", "unset")
    if cached != "unset":
        return cached
    probe = streams.run_in(env, ["id", "-u", DESKTOP_USER], timeout=15, passive=True)
    user = DESKTOP_USER if probe.returncode == 0 else None
    env._bd_desktop_user = user
    return user


_CHECK_BINARIES = "for b in " + " ".join(_REQUIRED) + '; do command -v "$b" >/dev/null 2>&1 || echo "$b"; done'


def missing_binaries(env: Any) -> list[str]:
    proc = streams.probe_in(env, ["bash", "-c", _CHECK_BINARIES], user=_user_for(env), timeout=20)
    return [b for b in proc.stdout.decode("utf-8", "replace").split() if b]


def _published_command(rdir: str) -> str:
    path = shlex.quote(rdir)
    return f'kill -0 "$(cat {path}/launcher.pid 2>/dev/null)" 2>/dev/null && test -S {path}/rfb.sock && cat {path}/env'


def _parse_published(raw: bytes) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in raw.decode("utf-8", "replace").splitlines():
        k, sep, v = line.partition("=")
        if sep:
            out[k.strip()] = v.strip()
    return out


def _published(env: Any, rdir: str) -> dict[str, str]:
    proc = streams.probe_in(env, ["bash", "-c", _published_command(rdir)], user=_user_for(env), timeout=15)
    return _parse_published(proc.stdout) if proc.returncode == 0 else {}


def published_env(env: Any, profile: str) -> dict[str, str]:
    return _published(env, _remote_dir(env, profile))


def start(env: Any, profile: str, *, geometry: str, wait_seconds: float = 20.0,
          browser_exec: Optional[str] = None, browser_exec_line: Optional[str] = None) -> dict[str, str]:
    """Bring the screen up inside ``env`` (idempotent); returns the published env. Raises RuntimeError naming
    the blocker."""
    from tools.bot_desktop.browser_memory import configure
    configure(env)
    rdir = _remote_dir(env, profile)
    live = _published(env, rdir)
    if live.get("DISPLAY"):
        if browser_exec_line:
            request = json.dumps({'config_home': desktop_config_dir(env, profile),
                                  'exec_line': browser_exec_line}).encode()
            refreshed = streams.run_in(env, ['python3', browser_launch_path(env), '--refresh-dock'],
                                       stdin=request, user=_user_for(env), timeout=15)
            if refreshed.returncode:
                raise RuntimeError('Could not refresh the existing native Browser launcher')
        # Adopting a screen the sandbox kept while this host's state was lost (fresh HERMES_HOME, a stop()
        # whose kill missed): without the marker, status/thumbnail/stop would not know it is ours.
        return _record(env, rdir, profile, live)
    _marker().unlink(missing_ok=True)
    user = _user_for(env)
    launcher = (Path(__file__).with_name("launcher.sh").read_bytes())
    wallpaper = Path(__file__).with_name("wallpaper.png").read_bytes()
    config_dir = desktop_config_dir(env, profile)
    seed = (
        f"set -e; mkdir -p {shlex.quote(str(Path(config_dir).parent))};"
        f" if [ ! -d {shlex.quote(config_dir)} ] && [ -d {shlex.quote(rdir + '/xdg')} ]; then"
        f" cp -a {shlex.quote(rdir + '/xdg')} {shlex.quote(config_dir)}; fi;"
        f" mkdir -p {shlex.quote(config_dir)}; rm -rf {shlex.quote(rdir)}; mkdir -p {shlex.quote(rdir)}; cd {shlex.quote(rdir)};"
        f" echo {shlex.quote(base64.b64encode(launcher).decode())} | base64 -d > launcher.sh;"
        f" echo {shlex.quote(base64.b64encode(wallpaper).decode())} | base64 -d > wallpaper.png;"
        " chmod 0700 . launcher.sh"
    )
    num = 20  # one profile per sandbox; the launcher's stale-lock logic handles a leftover :20
    child_env = {
        "HERMES_BD_PROFILE": profile, "HERMES_BD_DISPLAY_NUM": str(num), "HERMES_BD_SOCKET": f"{rdir}/rfb.sock",
        "HERMES_BD_XAUTH": f"{rdir}/Xauthority", "HERMES_BD_ENV_FILE": f"{rdir}/env",
        "HERMES_BD_CONFIG_HOME": config_dir, "HERMES_BD_GEOMETRY": geometry, "HERMES_BD_WALLPAPER": f"{rdir}/wallpaper.png",
    }
    if browser_exec and browser_exec_line:
        child_env["HERMES_BD_BROWSER_EXEC"] = browser_exec
        child_env["HERMES_BD_BROWSER_EXEC_LINE"] = browser_exec_line
    # The launcher must outlive this exec (docker exec / ssh) and be its own session so stop() can take the
    # whole group (Xvnc, dbus, Xfce) with one kill. `setsid -f` forks, so `$!` would be the wrong pid: the
    # launcher records ITS OWN pid (= its session id) before doing anything else.
    spawn = (f"cd {shlex.quote(rdir)} && setsid -f bash -c "
             f"'echo $$ > launcher.pid; exec bash launcher.sh' > launcher.log 2>&1 < /dev/null; "
             f"for _ in 1 2 3 4 5 6 7 8 9 10; do [ -s launcher.pid ] && break; sleep 0.1; done; [ -s launcher.pid ]")
    # Transmit the script via stdin so the stale-process scan cannot match the exec command itself.
    # Keep one exec lease across seeding, launch, and readiness polling.
    cleanup = _stop_command(rdir)
    script = f"""
set -e
missing=$({_CHECK_BINARIES})
if [ -n "$missing" ]; then printf '%s\\n' "$missing"; exit 2; fi
if [ -d {shlex.quote(rdir)} ]; then ( {cleanup} ) || true; fi
{seed}
{spawn}
deadline=$((SECONDS + {math.ceil(wait_seconds)}))
while (( SECONDS < deadline )); do
    if ready=$({_published_command(rdir)}); then
        printf '%s\\n' "$ready"
        exit 0
    fi
    sleep 0.1
done
tail -c 2000 launcher.log >&2 || true
( {cleanup} ) || true
exit 1
"""
    proc = streams.run_in(env, ["bash", "-s"], stdin=script.encode(), child_env=child_env, user=user,
                          timeout=max(30, wait_seconds + 10))
    if proc.returncode == 2 and proc.stdout:
        missing = ", ".join(proc.stdout.decode("utf-8", "replace").split())
        raise RuntimeError(
            f"Bot Desktop needs {missing} inside the terminal backend's sandbox. The configured image "
            f"does not have them; use {SANDBOX_IMAGE_HINT} (the default sandbox base plus the desktop stack) as "
            f"terminal.docker_image / modal_image / singularity_image, or set bot_desktop.placement: gateway.")
    live = _parse_published(proc.stdout) if proc.returncode == 0 else {}
    if not live.get("DISPLAY"):
        raise RuntimeError(f"sandbox desktop could not start or did not publish its display within {wait_seconds:.0f}s:\n"
                           f"{proc.stderr.decode('utf-8', 'replace')[-2000:]}")
    logger.info("Bot Desktop for profile %s up inside %s on %s", profile, type(env).__name__, live["DISPLAY"])
    return _record(env, rdir, profile, live)


def _record(env: Any, rdir: str, profile: str, live: dict[str, str]) -> dict[str, str]:
    from utils import atomic_json_write

    _marker().parent.mkdir(parents=True, exist_ok=True)
    atomic_json_write(_marker(), {"display": live["DISPLAY"], "dir": rdir, "profile": profile,
                                  **_owner_identity(env)}, mode=0o600)
    return live


def _stop_command(rdir: str) -> str:
    q = shlex.quote(rdir)
    return f"""
live=0
p=$(cat {q}/launcher.pid 2>/dev/null) || p=
if [ -n "$p" ] && kill -0 "$p" 2>/dev/null; then live=1; kill -TERM -- -"$p" 2>/dev/null || kill -TERM "$p" 2>/dev/null; fi
for pid in $(pgrep -f -- {shlex.quote(rdir + "/")} 2>/dev/null); do [ "$pid" != "$$" ] && {{ live=1; kill -TERM "$pid" 2>/dev/null; }}; done
[ "$live" = 0 ] || sleep 0.5
for pid in $(pgrep -f -- {shlex.quote(rdir + "/")} 2>/dev/null); do [ "$pid" != "$$" ] && kill -KILL "$pid" 2>/dev/null; done
rm -f {q}/env {q}/launcher.pid {q}/rfb.sock
[ "$live" = 1 ]
"""


def stop(env: Any, profile: str) -> bool:
    """Kill the launcher's session and any process still holding this screen's own socket or Xauthority."""
    script = _stop_command(_remote_dir(env, profile))
    proc = streams.run_in(env, ["bash", "-s"], stdin=script.encode(), user=_user_for(env), timeout=30, passive=True)
    _marker().unlink(missing_ok=True)
    return proc.returncode == 0


def open_rfb_stream(env: Any, profile: str) -> subprocess.Popen:
    """Popen whose stdin/stdout carry the RFB bytes of the sandbox's Xvnc."""
    rdir = _remote_dir(env, profile)
    return streams.open_stream(env, ["python3", "-c", _RELAY, f"{rdir}/rfb.sock"],
                               user=_user_for(env), passive=True)


def cua_mcp_invocation(env: Any, profile: str, published: dict[str, str]) -> tuple[str, list[str]]:
    """``(command, args)`` for ``StdioServerParameters``: the backend's exec prefix running ``cua-driver mcp`` on
    the sandbox display."""
    argv = streams.remote_command(env, ["cua-driver", "mcp", "--no-overlay"], child_env=published,
                                  user=_user_for(env), interactive=True, passive=True)
    if argv is None:
        raise RuntimeError(f"{type(env).__name__} cannot host cua-driver")
    return argv[0], argv[1:]
