"""A main-inbox schedule's monitor_script runs in the employee sandbox, never in the shared Hermes process."""

from contextlib import nullcontext
import json
import re
import shlex

_URL_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")


def validate_monitor_script(path):
    """The path names a file in the employee sandbox; relative paths start at the terminal working directory."""
    if not isinstance(path, str) or not path.strip():
        raise ValueError("monitor_script must name a script file in the employee workspace.")
    value = path.strip()
    if _URL_SCHEME_RE.match(value):
        raise ValueError("monitor_script must be a plain file path in the employee workspace, not a URL.")
    if value.startswith("-") or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError("monitor_script must be a plain file path in the employee workspace, not a command line.")
    return value


def monitor_command(path):
    # Interpreter by extension, like native cron scripts: the shebang is not honoured.
    value = validate_monitor_script(path)
    interpreter = "bash" if value.lower().endswith((".sh", ".bash")) else "python3"
    return f"{interpreter} {shlex.quote(value)}"


def run_sandbox_monitor(path):
    """Return ``(ok, output)``. A backend that cannot run the check is a failed check, never a change."""
    from cron.scheduler_script import _get_script_timeout
    from hermes_constants import get_hermes_home
    from tools.environments.kubernetes_lifecycle import idle_neutral_use
    from tools.terminal_scope import (
        TerminalPolicyUnavailable,
        get_terminal_scope,
        install_and_reset_profile_terminal_scope,
    )
    from tools.terminal_tool import FOREGROUND_MAX_TIMEOUT, _get_env_config, terminal_tool

    try:
        command = monitor_command(path)
    except ValueError as error:
        return False, str(error)

    # Bind the owning profile's terminal policy when invoked directly outside the scheduler tick,
    # and never read ambient shared-pod env vars or execute on the local host backend.
    scope = (
        install_and_reset_profile_terminal_scope(get_hermes_home())
        if get_terminal_scope() is None
        else nullcontext()
    )
    try:
        with scope:
            config = _get_env_config()
            if str(config.get("env_type") or "local").strip().lower() == "local":
                return False, "Sandbox monitor script requires an isolated terminal sandbox, not the local host backend."
            # A tick may start a sleeping sandbox, but only real employee work extends its idle deadline.
            with idle_neutral_use():
                # Relative paths start at the configured workspace, not at a cwd another session-less command left.
                result = json.loads(terminal_tool(
                    command,
                    timeout=min(_get_script_timeout(), FOREGROUND_MAX_TIMEOUT),
                    workdir=config["cwd"],
                ))
    except TerminalPolicyUnavailable as error:
        return False, f"Sandbox monitor script failed: {error}"

    output = result.get("output") or ""
    if result.get("error") or result.get("exit_code") != 0:
        parts = [f"Sandbox monitor script failed (exit code {result.get('exit_code')})"]
        parts.extend(str(part) for part in (result.get("error"), output) if part)
        return False, "\n".join(parts)
    return True, output
