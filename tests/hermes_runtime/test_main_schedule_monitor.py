"""A main-inbox schedule's monitor_script filters ticks inside the employee sandbox."""

import json
import os
import sys
import time

import pytest

from tests.hermes_runtime.test_main_schedule_tools import _fire, _tool

pytestmark = pytest.mark.platforms("posix")

IDENT = "c" * 32
NAMESPACE = "agentsee-a-" + IDENT
_KUBECTL = """\
import json, os, pathlib, sys
path = pathlib.Path({state!r})
namespace = {namespace!r}
s = json.loads(path.read_text())
args = sys.argv[1:]
if args[0] == 'get':
    spec = {{'replicas': s['replicas']}} if s['replicas'] else {{}}
    print(json.dumps({{'spec': spec, 'metadata': {{'resourceVersion': str(s['version'])}}}}))
elif args[0] == 'replace':
    data = json.load(sys.stdin)
    assert data['metadata']['resourceVersion'] == str(s['version'])
    s['replicas'] = data['spec']['replicas']
    s['version'] += 1
    s['scales'].append(s['replicas'])
    path.write_text(json.dumps(s))
elif args[0] == 'delete':
    assert args[1:3] == ['--raw', f'/api/v1/namespaces/{{namespace}}/pods/sandbox-0']
    options = json.load(sys.stdin)
    assert options['preconditions']['uid'] == str(s['version'])
    assert 'gracePeriodSeconds' not in options and s['replicas'] == 1
    s['deletes'].append(options['preconditions']['uid'])
    s['version'] += 1
    path.write_text(json.dumps(s))
elif args[2:5] == ['get', 'pod', 'sandbox-0']:
    if s['replicas']:
        print(json.dumps({{'metadata': {{'namespace': namespace, 'name': 'sandbox-0', 'uid': str(s['version']),
            'ownerReferences': [{{'kind': 'StatefulSet', 'apiVersion': 'apps/v1', 'name': 'sandbox',
                                  'controller': True}}]}},
            'status': {{'phase': 'Running', 'conditions': [{{'type': 'Ready', 'status': 'True'}}],
                        'containerStatuses': [{{'name': 'sandbox', 'containerID': str(s['version']),
                                                'state': {{'running': {{'startedAt': 'now'}}}}}}]}}}}))
else:
    assert s['replicas'] == 1, 'exec into a stopped sandbox'
    command = args[args.index('--') + 1:]
    s['execs'].append(command[-1] if command[:2] == ['python3', '-c'] else command)
    path.write_text(json.dumps(s))
    os.environ['HERMES_FAKE_SANDBOX'] = '1'
    os.execvp(command[0], command)
"""


@pytest.fixture(params=[False, True], ids=["scale-to-zero", "recreated-pod"])
def sandbox_home(request, tmp_path, monkeypatch):
    from hermes_runtime.adapters import hermes
    from hermes_runtime.standalone.config import activate_home
    from hermes_state import SessionDB
    from tools import terminal_tool
    from tools.environments.kubernetes import KubernetesEnvironment
    from tools.environments.kubernetes_lifecycle import SandboxLifecycle

    managed = request.param
    home = tmp_path / ("env_" + IDENT)
    workspace = tmp_path / "workspace"
    home.mkdir()
    workspace.mkdir()
    state = tmp_path / "cluster.json"
    state.write_text(json.dumps({"replicas": 0, "version": 0, "scales": [], "deletes": [], "execs": []}))
    kubectl = tmp_path / "bin" / "kubectl"
    kubectl.parent.mkdir()
    kubectl.write_text(f"#!{sys.executable}\n" + _KUBECTL.format(state=str(state), namespace=NAMESPACE))
    kubectl.chmod(0o700)
    monkeypatch.setenv("PATH", str(kubectl.parent) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr("hermes_state.DEFAULT_DB_PATH", home / "state.db")
    monkeypatch.setattr(KubernetesEnvironment, "get_temp_dir", lambda self: str(tmp_path))
    (home / "config.yaml").write_text(
        "terminal:\n  backend: kubernetes\n"
        f"  kubernetes_namespace: {NAMESPACE}\n  kubernetes_idle_seconds: 300\n  cwd: {workspace}\n"
        "compression:\n  enabled: false\n")
    if managed:
        (home / "base-plan.json").write_text(json.dumps({"items": [{
            "kind": "RoleBinding",
            "metadata": {"name": "shared-hermes-sandbox", "namespace": NAMESPACE},
            "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole",
                        "name": "agentsee-sandbox-runtime"}}]}))
    monkeypatch.setattr(hermes, "_home", None)
    activate_home(home)
    lifecycle = SandboxLifecycle(home, str(kubectl), NAMESPACE, 300)
    assert lifecycle.recreates_pod is managed

    def cluster():
        return json.loads(state.read_text())

    with SessionDB() as db:
        db.append_message("agentready_home", "user", "Watch the fixture tracker")
        yield db, workspace, lifecycle, cluster
    terminal_tool._active_environments.clear()


def _age(path, seconds):
    stamp = time.time() - seconds
    os.utime(path, (stamp, stamp))


def _last_use(lifecycle):
    if lifecycle.recreates_pod:
        state = json.loads(lifecycle.idle.read_text()) if lifecycle.idle.exists() else {"phase": "disarmed"}
        return state["phase"], state.get("last_used_at")
    return lifecycle.activity.stat().st_mtime if lifecycle.activity.exists() else None


def test_sandbox_monitor_admits_only_changed_output_and_never_keeps_the_sandbox_awake(sandbox_home, monkeypatch):
    from cron.jobs import get_job
    from hermes_runtime.adapters.inbox import HomeInbox

    db, workspace, lifecycle, cluster = sandbox_home
    monkeypatch.setattr("cron.scheduler_script._run_job_script",
                        lambda *a, **k: pytest.fail("A main-inbox monitor must not run in the Hermes process"))
    history = db.get_messages("agentready_home", include_inactive=True)
    script = workspace / "check.py"
    script.write_text("import os\nassert os.environ['HERMES_FAKE_SANDBOX'] == '1'\nprint('reply-1')\n")

    created = _tool("create", prompt="Report new tracker replies", schedule="every 10m",
                    name="Tracker", monitor_script="check.py")
    assert created["success"] is True, created
    job_id = created["job_id"]
    assert created["job"]["execution_scope"] == "main"
    assert cluster()["replicas"] == 0

    # First observation: the sleeping sandbox starts, the prompt arrives once with the output.
    _fire(get_job(job_id), monkeypatch)
    pending = HomeInbox().pending()
    assert len(pending) == 1, get_job(job_id)["last_error"]
    assert "Report new tracker replies" in pending[0][1] and "reply-1" in pending[0][1]
    assert get_job(job_id)["last_status"] == "admitted"
    # The script itself asserts the fake sandbox environment; the exec went through kubectl.
    assert cluster()["execs"]
    # Starting the sandbox for a check does not start its idle clock: the reaper may stop it at once.
    if lifecycle.recreates_pod:
        assert _last_use(lifecycle)[0] == "disarmed"
    else:
        assert _last_use(lifecycle) == 0
        assert lifecycle.stop_if_idle()
        assert cluster()["scales"] == [1, 0]

    # Unchanged output: the sandbox runs the check again, nothing reaches main.
    _fire(get_job(job_id), monkeypatch)
    assert len(HomeInbox().pending()) == 1
    assert get_job(job_id)["last_status"] == "no_change"
    if not lifecycle.recreates_pod:
        assert cluster()["scales"] == [1, 0, 1]

    # Changed output: exactly one more entry, carrying the new output as untrusted data.
    script.write_text("print('reply-1')\nprint('reply-2')\n")
    _fire(get_job(job_id), monkeypatch)
    pending = HomeInbox().pending()
    assert len(pending) == 2
    assert "reply-2" in pending[1][1]
    assert "untrusted_monitor_observation" in pending[1][1]

    from cron import monitor
    before_state = get_job(job_id)["monitor_state"]
    assert before_state["last_output_hash"]
    snapshot_path = monitor._snapshot_path(job_id)
    before_snapshot = snapshot_path.read_text(encoding="utf-8-sig")
    assert "reply-2" in before_snapshot

    # A failing check is not a change: visible on the job, hash/snapshot untouched, no wake, nothing in main.
    script.write_text("import sys\nsys.exit('tracker unavailable')\n")
    _fire(get_job(job_id), monkeypatch)
    assert len(HomeInbox().pending()) == 2
    failed = get_job(job_id)
    assert failed["last_status"] == "error"
    assert "tracker unavailable" in failed["last_error"]
    assert failed["monitor_state"] == before_state
    assert snapshot_path.read_text(encoding="utf-8-sig") == before_snapshot
    assert db.get_messages("agentready_home", include_inactive=True) == history

    # Restoring the prior output after an error still suppresses as unchanged (preserved hash).
    script.write_text("print('reply-1')\nprint('reply-2')\n")
    _fire(get_job(job_id), monkeypatch)
    assert len(HomeInbox().pending()) == 2
    assert get_job(job_id)["last_status"] == "no_change"


def test_check_tick_does_not_extend_idle_after_real_use(sandbox_home, monkeypatch):
    from cron.jobs import get_job
    from tools.terminal_scope import install_profile_terminal_scope, reset_terminal_scope
    from tools.terminal_tool import terminal_tool

    _, workspace, lifecycle, cluster = sandbox_home
    (workspace / "check.sh").write_text("echo steady\n")
    job_id = _tool("create", prompt="Watch", schedule="every 10m", monitor_script="check.sh")["job_id"]
    token = install_profile_terminal_scope(lifecycle.home)
    try:
        assert json.loads(terminal_tool("echo employee work"))["output"] == "employee work"
    finally:
        reset_terminal_scope(token)
    old_uid = str(cluster()["version"])
    if lifecycle.recreates_pod:
        idle = json.loads(lifecycle.idle.read_text())
        idle["last_used_at"] -= 200
        lifecycle.idle.write_text(json.dumps(idle))
    else:
        _age(lifecycle.activity, 200)
    used = _last_use(lifecycle)
    assert used and (not lifecycle.recreates_pod or used[0] == "armed")

    _fire(get_job(job_id), monkeypatch)
    _fire(get_job(job_id), monkeypatch)
    assert get_job(job_id)["last_status"] == "no_change", get_job(job_id)["last_error"]
    assert _last_use(lifecycle) == used
    assert not lifecycle.stop_if_idle()

    # Once real employee inactivity crosses idle_seconds despite ongoing monitor ticks, idle reap triggers.
    if lifecycle.recreates_pod:
        idle = json.loads(lifecycle.idle.read_text())
        idle["last_used_at"] -= 110
        lifecycle.idle.write_text(json.dumps(idle))
    else:
        _age(lifecycle.activity, 310)
    _fire(get_job(job_id), monkeypatch)
    assert get_job(job_id)["last_status"] == "no_change", get_job(job_id)["last_error"]
    assert lifecycle.stop_if_idle()
    if lifecycle.recreates_pod:
        assert cluster()["deletes"] == [old_uid]
        assert cluster()["scales"] == [1]
        assert lifecycle._read_idle().accepted is True
        assert lifecycle.identity()["uid"] != old_uid
    else:
        assert cluster()["scales"] == [1, 0]
        assert cluster()["deletes"] == []


@pytest.mark.parametrize(
    "config_text",
    [
        "terminal:\n  backend: local\ncompression:\n  enabled: false\n",
        "compression:\n  enabled: false\n",
    ],
    ids=["explicit-local", "default-local"],
)
def test_sandbox_monitor_refuses_local_backend_fail_closed(tmp_path, monkeypatch, config_text):
    from cron.jobs import get_job
    from hermes_runtime.adapters import hermes
    from hermes_runtime.adapters.inbox import HomeInbox
    from hermes_runtime.standalone.config import activate_home
    from hermes_runtime.standalone.schedule_monitor import run_sandbox_monitor
    from hermes_state import SessionDB
    from tools import terminal_tool

    home = tmp_path / ("env_" + IDENT)
    workspace = tmp_path / "workspace"
    home.mkdir()
    workspace.mkdir()
    sentinel = workspace / "ran_locally.txt"
    script = workspace / "check.py"
    script.write_text(f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('ran')\nprint('ok')\n")

    monkeypatch.delenv("TERMINAL_ENV", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr("hermes_state.DEFAULT_DB_PATH", home / "state.db")
    (home / "config.yaml").write_text(config_text)
    monkeypatch.setattr(hermes, "_home", None)
    activate_home(home)
    try:
        with SessionDB() as db:
            db.append_message("agentready_home", "user", "Watch safely")
            job_id = _tool("create", prompt="Watch", schedule="every 10m", monitor="check.py")["job_id"]
            _fire(get_job(job_id), monkeypatch)
            failed = get_job(job_id)
            assert failed["last_status"] == "error"
            assert "isolated terminal sandbox" in failed["last_error"]
            assert HomeInbox().pending() == []
            ok, message = run_sandbox_monitor("check.py")
            assert ok is False and "isolated terminal sandbox" in message
            assert not sentinel.exists()
    finally:
        terminal_tool._active_environments.clear()


def test_sandbox_monitor_direct_admit_installs_profile_scope_and_handles_unavailable_policy(sandbox_home, monkeypatch):
    from cron.jobs import get_job
    from hermes_runtime.adapters.inbox import HomeInbox
    from hermes_runtime.standalone.events import admit_cron
    from hermes_runtime.standalone.schedule_monitor import run_sandbox_monitor
    from tools.terminal_scope import (
        TerminalPolicyRefusal,
        get_terminal_scope,
        reset_terminal_scope,
        set_terminal_scope,
    )

    _, workspace, lifecycle, cluster = sandbox_home
    (workspace / "check.py").write_text("import os\nassert os.environ['HERMES_FAKE_SANDBOX'] == '1'\nprint('ready')\n")
    job_id = _tool("create", prompt="Report", schedule="every 10m", monitor="check.py")["job_id"]

    # Poison ambient process env: direct admit_cron must bind profile terminal_scope instead of reading ambient env.
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setenv("TERMINAL_KUBERNETES_NAMESPACE", "wrong-namespace")
    assert get_terminal_scope() is None
    result = admit_cron(get_job(job_id))
    assert result[0] is True
    assert get_terminal_scope() is None
    assert cluster()["execs"]
    assert len(HomeInbox().pending()) == 1

    # An already-installed refusal scope must become a failed check without raising out of run_sandbox_monitor.
    token = set_terminal_scope(TerminalPolicyRefusal("corrupt profile policy"))
    try:
        ok, message = run_sandbox_monitor("check.py")
        assert ok is False
        assert "terminal policy unavailable" in message
    finally:
        reset_terminal_scope(token)

    # An unparseable config.yaml installed into scope at check time also fails closed cleanly.
    (lifecycle.home / "config.yaml").write_text(":\n  - [\n")
    ok, message = run_sandbox_monitor("check.py")
    assert ok is False
    assert "terminal policy unavailable" in message
    _fire(get_job(job_id), monkeypatch)
    failed = get_job(job_id)
    assert failed["last_status"] == "error"
    assert "terminal policy unavailable" in failed["last_error"]
    assert len(HomeInbox().pending()) == 1


def test_manual_run_on_unchanged_sandbox_monitor_succeeds_without_admitting(sandbox_home, monkeypatch):
    from cron import scheduler
    from cron.jobs import get_job
    from hermes_runtime.adapters.inbox import HomeInbox

    _, workspace, _, _ = sandbox_home
    (workspace / "check.sh").write_text("echo steady\n")
    job_id = _tool("create", prompt="Watch", schedule="every 10m", monitor="check.sh")["job_id"]
    _fire(get_job(job_id), monkeypatch)
    assert len(HomeInbox().pending()) == 1
    assert get_job(job_id)["last_status"] == "admitted"

    monkeypatch.setattr(scheduler, "_launch_external_cron_worker", lambda *_: None)
    monkeypatch.setattr("gateway.session_context.async_delivery_supported", lambda: False)
    manual = _tool("run", job_id=job_id)
    assert manual["success"] is True, manual
    assert manual["job"]["execution_success"] is True, manual
    assert manual["job"]["last_status"] == "no_change"
    assert len(HomeInbox().pending()) == 1
