"""Lifecycle against an enrolled managed workload with an inactive replica."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
from threading import Barrier, Event
import time
from types import SimpleNamespace

import pytest

from tools.bot_desktop import lease
from tools.environments.base import EnvironmentConnectionError
from tools.environments.kubernetes_lifecycle import SandboxLifecycle

pytestmark = pytest.mark.platforms("posix")


@pytest.fixture
def sandbox(monkeypatch, tmp_path):
    profile = tmp_path / ("env_" + "a" * 32)
    profile.mkdir()
    namespace = "agentsee-a-" + "a" * 32
    lifecycle = SandboxLifecycle(profile, "/usr/bin/kubectl", namespace, 300)
    state = {"replicas": 0, "version": 0, "pod": {}, "scales": []}

    def pod(identity):
        return {
            "metadata": {"namespace": namespace, "name": "sandbox-0", "uid": identity,
                         "ownerReferences": [{"kind": "StatefulSet", "apiVersion": "apps/v1",
                                              "name": "sandbox", "controller": True}]},
            "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}],
                       "containerStatuses": [{"name": "sandbox", "containerID": "containerd://" + identity,
                                              "state": {"running": {"startedAt": "now"}}}]},
        }

    def scale(replicas, version):
        assert version == str(state["version"])
        state["scales"].append(replicas)
        state["version"] += 1
        state["replicas"] = replicas
        state["pod"] = pod("generation-" + str(state["version"])) if replicas else {}

    monkeypatch.setattr(lifecycle, "_scale", lambda: (state["replicas"], str(state["version"])))
    monkeypatch.setattr(lifecycle, "_set_scale", scale)
    monkeypatch.setattr(lifecycle, "_pod", lambda: state["pod"])
    return lifecycle, state, pod


def _age(path, seconds):
    timestamp = time.time() - seconds
    os.utime(path, (timestamp, timestamp))


def test_two_requests_start_one_pod_and_post_idle_request_gets_new_generation(sandbox):
    lifecycle, state, _ = sandbox
    barrier = Barrier(2)

    def run():
        barrier.wait(timeout=2)
        with lifecycle.active() as (identity, _):
            return identity["uid"]

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert list(workers.map(lambda _: run(), range(2))) == ["generation-1"] * 2
    assert state["scales"] == [1]
    _age(lifecycle.activity, 301)
    assert lifecycle.stop_if_idle()
    with lifecycle.active() as (identity, _):
        assert identity["uid"] == "generation-3"
    assert state["scales"] == [1, 0, 1]


def test_request_waits_for_old_ready_pod_to_disappear(sandbox, monkeypatch):
    lifecycle, state, pod = sandbox
    old = pod("old")
    pod_reads = iter((old, {}))

    def read_pod():
        current = next(pod_reads, None)
        if current == {}:
            # The StatefulSet controller can update status as the former Pod goes away.
            state["version"] += 1
        return state["pod"] if current is None else current

    monkeypatch.setattr(lifecycle, "_pod", read_pod)
    with pytest.raises(EnvironmentConnectionError, match="stopping"):
        with lifecycle.active(wake=False, expected_uid="old"):
            pytest.fail("should not admit a command to the old pod")
    assert state["scales"] == []
    with lifecycle.active() as (identity, _):
        assert identity["uid"] == "generation-2"
    assert state["scales"] == [1]


def test_cold_start_allows_time_to_pull_the_sandbox_image(sandbox, monkeypatch):
    lifecycle, state, _ = sandbox
    elapsed = 0.0

    def sleep(seconds):
        nonlocal elapsed
        elapsed += seconds

    def read_pod():
        if state["replicas"] and elapsed < 38:
            return {"status": {"phase": "Pending"}}
        return state["pod"]

    monkeypatch.setattr("tools.environments.kubernetes_lifecycle.time",
                        SimpleNamespace(monotonic=lambda: elapsed, sleep=sleep))
    monkeypatch.setattr(lifecycle, "_pod", read_pod)

    with lifecycle.active() as (identity, _):
        assert identity["uid"] == "generation-1"
    assert state["scales"] == [1]


def test_status_never_wakes_and_active_exec_or_human_use_defers_stop(sandbox):
    lifecycle, state, _ = sandbox
    with pytest.raises(EnvironmentConnectionError, match="not ready"):
        lifecycle.identity()
    assert not lifecycle.stop_if_idle()
    assert state["scales"] == []
    admitted, finished = Event(), Event()

    def run():
        with lifecycle.active():
            admitted.set()
            assert finished.wait(timeout=3)

    with ThreadPoolExecutor(max_workers=1) as workers:
        command = workers.submit(run)
        try:
            assert admitted.wait(timeout=2)
            _age(lifecycle.activity, 310)
            assert not lifecycle.stop_if_idle()
        finally:
            finished.set()
        command.result(timeout=3)
    assert not lifecycle.stop_if_idle()  # Completion starts the idle clock.
    _age(lifecycle.activity, 310)
    active = lease.acquire("viewer", profile_key=str(lifecycle.home))
    assert not lifecycle.stop_if_idle()
    lease.release("viewer", expected_epoch=active.epoch, profile_key=str(lifecycle.home))
    assert not lifecycle.stop_if_idle()  # Closing the viewer starts the idle clock.
    _age(Path(lifecycle.home) / "bot-desktop" / "lease.json", 310)
    assert lifecycle.stop_if_idle()
    assert state["scales"] == [1, 0]


@pytest.mark.parametrize("spec", ({"spec": None}, {"spec": []}, {}))
def test_scale_requires_a_valid_spec(tmp_path, monkeypatch, spec):
    from types import SimpleNamespace

    namespace = "agentsee-a-" + "a" * 32
    lifecycle = SandboxLifecycle(tmp_path / ("env_" + "a" * 32), "/usr/bin/kubectl", namespace, 300)
    response = json.dumps({"metadata": {"resourceVersion": "1"}, **spec})
    monkeypatch.setattr("tools.environments.kubernetes_lifecycle.run_capture",
                        lambda *args, **kwargs: SimpleNamespace(stdout=response))
    with pytest.raises(EnvironmentConnectionError, match="Cannot read the managed Kubernetes sandbox scale"):
        lifecycle._scale()


@pytest.mark.parametrize("managed", [False, True])
def test_cached_terminal_wakes_after_retirement_but_stream_probe_does_not(tmp_path, monkeypatch, managed):
    from tools.environments import streams
    from tools.environments.kubernetes import KubernetesEnvironment

    profile = tmp_path / ("env_" + "a" * 32)
    profile.mkdir()
    namespace = "agentsee-a-" + "a" * 32
    monkeypatch.setenv("HERMES_HOME", str(profile))
    if managed:
        _enroll_job(SandboxLifecycle(profile, "kubectl", namespace, 300))
    state = tmp_path / "replicas.json"
    state.write_text(json.dumps({"replicas": 0, "version": 0, "scales": []}))
    kubectl = tmp_path / "kubectl"
    kubectl.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        f"path = pathlib.Path({str(state)!r})\n"
        f"namespace = {namespace!r}\n"
        "s = json.loads(path.read_text())\n"
        "args = sys.argv[1:]\n"
        "if args[0] == 'get':\n"
        "    assert args[2].endswith('/statefulsets/sandbox/scale')\n"
        "    spec = {'replicas': s['replicas']} if s['replicas'] else {}\n"
        "    print(json.dumps({'spec':spec,'metadata':{'resourceVersion':str(s['version'])}}))\n"
        "elif args[0] == 'replace':\n"
        "    data = json.load(sys.stdin)\n"
        "    assert args[2].endswith('/statefulsets/sandbox/scale')\n"
        "    assert data['metadata']['resourceVersion'] == str(s['version'])\n"
        "    s['replicas'] = data['spec']['replicas']\n"
        "    s['version'] += 1\n"
        "    s['scales'].append(s['replicas'])\n"
        "    path.write_text(json.dumps(s))\n"
        "elif args[0] == 'delete':\n"
        "    options = json.load(sys.stdin)\n"
        "    assert options['preconditions']['uid'] == str(s['version'])\n"
        "    assert 'gracePeriodSeconds' not in options and s['replicas'] == 1\n"
        "    s['version'] += 1\n"
        "    path.write_text(json.dumps(s))\n"
        "elif args[2:5] == ['get', 'pod', 'sandbox-0']:\n"
        "    if s['replicas']:\n"
        "        print(json.dumps({'metadata': {'namespace':namespace,'name':'sandbox-0','uid':str(s['version']),"
        "'ownerReferences':[{'kind':'StatefulSet','apiVersion':'apps/v1','name':'sandbox','controller':True}]},"
        "'status':{'phase':'Running','conditions':[{'type':'Ready','status':'True'}],"
        "'containerStatuses':[{'name':'sandbox','containerID':str(s['version']),'state':{'running':{'startedAt':'now'}}}]}}))\n"
        "else:\n"
        "    assert s['replicas'] == 1\n"
        "    command = args[args.index('--') + 1:]\n"
        "    os.execvp(command[0], command)\n"
    )
    kubectl.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setattr(KubernetesEnvironment, "get_temp_dir", lambda self: str(tmp_path))

    def make_env(probe_only=False):
        return KubernetesEnvironment(namespace, "sandbox-0", "sandbox", cwd=str(tmp_path),
                                      probe_only=probe_only, idle_seconds=300)

    with pytest.raises(EnvironmentConnectionError, match="not ready"):
        make_env(probe_only=True)
    assert json.loads(state.read_text())["scales"] == []
    env = make_env()
    assert env.execute("printf first")["output"].strip() == "first"
    old_uid = env.kubernetes_identity["uid"]
    def age_use():
        if managed:
            idle = env.lifecycle.idle
            value = json.loads(idle.read_text())
            value["last_used_at"] -= 301
            idle.write_text(json.dumps(value))
        else:
            _age(env.lifecycle.activity, 301)

    age_use()
    activity = env.lifecycle.idle if managed else env.lifecycle.activity
    last_use = activity.stat().st_mtime_ns
    probe = make_env(probe_only=True)
    assert streams.run_in(probe, ["printf", "watchdog receipt"]).stdout == b"watchdog receipt"
    assert activity.stat().st_mtime_ns == last_use
    with pytest.raises(EnvironmentConnectionError, match="cannot activate"):
        probe.activate()
    assert env.lifecycle.stop_if_idle()
    assert streams.run_in(probe, ["printf", "forbidden"]).returncode == 125
    assert streams.probe_in(env, ["printf", "forbidden"]).returncode == 125
    assert json.loads(state.read_text())["scales"] == ([1] if managed else [1, 0])
    assert env.execute("printf next")["output"].strip() == "next"
    assert env.kubernetes_identity["uid"] != old_uid
    assert json.loads(state.read_text())["scales"] == ([1] if managed else [1, 0, 1])
    age_use()
    assert env.lifecycle.stop_if_idle()
    result = streams.run_in(env, ["printf", "workspace request"])
    assert result.stdout == b"workspace request"
    assert json.loads(state.read_text())["scales"] == ([1] if managed else [1, 0, 1, 0, 1])


def test_mcp_tool_dispatch_wakes_new_pod_and_holds_it_through_rpc(sandbox, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from tools import mcp_tool, mcp_tool_discovery, mcp_tool_handlers, mcp_tool_loop
    from tools.mcp_tool_scope import _resolve_server_key

    lifecycle, state, _ = sandbox
    with lifecycle.active() as (old, _):
        old_uid = old['uid']
    _age(lifecycle.activity, 301)
    assert lifecycle.stop_if_idle()
    server = mcp_tool.MCPServerTask('remote-pilot')
    server._config = {'url': 'https://example.test/mcp'}
    server._http_sandbox_uid = old_uid
    server._recycled_reason = 'sandbox_idle'
    monkeypatch.setitem(mcp_tool._servers, _resolve_server_key(server.name), server)
    monkeypatch.setattr('tools.environments.network_transport.on_demand_sandbox_lifecycle', lambda: lifecycle)
    monkeypatch.setattr(mcp_tool_handlers, '_trust_gate_check', lambda *_: None)
    monkeypatch.setattr(mcp_tool_handlers, '_check_circuit_breaker', lambda *_: None)
    monkeypatch.setattr(mcp_tool_loop, '_run_on_mcp_loop', lambda factory, **_: asyncio.run(factory()))
    calls = []

    async def call_tool(tool, *, arguments):
        _age(lifecycle.activity, 301)
        assert not lifecycle.stop_if_idle()  # The registered handler still owns the lifecycle lease.
        calls.append((tool, arguments))
        return SimpleNamespace(isError=False, content=[], structuredContent={'ok': True})

    def reconnect(name, task, *, sandbox_uid):
        assert name == server.name and task is server and state['replicas'] == 1
        assert sandbox_uid == state['pod']['metadata']['uid'] != old_uid
        server._http_sandbox_uid = sandbox_uid
        server._recycled_reason = None
        server.session = SimpleNamespace(call_tool=call_tool)
        server._ready.set()
        return True

    monkeypatch.setattr(mcp_tool_discovery, '_request_lazy_reconnect', reconnect)
    assert mcp_tool_handlers._make_check_fn(server.name)()  # Known schemas stay available while asleep.
    assert state['scales'] == [1, 0]
    handler = mcp_tool_handlers._make_tool_handler(server.name, 'run', 20)
    assert 'error' not in json.loads(handler({'message': 'fixture'}))
    assert calls == [('run', {'message': 'fixture'})]
    assert state['scales'] == [1, 0, 1]
    assert not lifecycle.stop_if_idle()  # Completing the real RPC restarted the idle clock.
    _age(lifecycle.activity, 301)
    assert lifecycle.stop_if_idle()
    assert state['scales'] == [1, 0, 1, 0]


@pytest.mark.asyncio
async def test_mcp_connection_loop_is_passive_and_releases_its_forwarding_listener(sandbox, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from tools import mcp_tool
    from tools.environments import network_transport, streams

    lifecycle, state, _ = sandbox
    server = mcp_tool.MCPServerTask('remote-receipts-fixture')
    config = {'url': 'https://example.test/mcp'}
    connected = asyncio.Event()
    closed = []
    env = SimpleNamespace(lifecycle=SimpleNamespace(home=None))
    from hermes_constants import get_hermes_home
    env.lifecycle.home = get_hermes_home()
    relay_key = (id(env), 'fixture', 443, 1.0, None)
    monkeypatch.setattr(streams, '_forwards', {})

    async def prepare(task, value):
        task._config = value
        return True

    def probe():
        if not state['replicas']:
            raise network_transport.SandboxNetworkDormant('no pod')
        return env

    async def serve(task, value):
        assert value == config and network_transport.sandbox_environment() is env
        streams._forwards[relay_key] = SimpleNamespace(close=lambda: closed.append(True))
        connected.set()
        await task._shutdown_event.wait()
        return 'shutdown'

    monkeypatch.setattr(mcp_tool.MCPServerTask, '_prepare_run', prepare)
    monkeypatch.setattr(mcp_tool.MCPServerTask, '_run_http', serve)
    monkeypatch.setattr(network_transport, '_probe_on_demand_environment', probe)
    worker = asyncio.create_task(server.run(config))
    try:
        await asyncio.wait_for(server._ready.wait(), 3)
        assert server._recycled_reason == 'sandbox_idle' and state['scales'] == []
        assert network_transport._passive_environment.get() is None
        with lifecycle.active():
            last_use = lifecycle.activity.stat().st_mtime_ns
            server._reconnect_event.set()
            await asyncio.wait_for(connected.wait(), 3)
            assert lifecycle.activity.stat().st_mtime_ns == last_use
            server._shutdown_event.set()
            await asyncio.wait_for(worker, 3)
        assert state['scales'] == [1] and not streams._forwards and closed == [True]
    finally:
        if not worker.done():
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker


def _enroll_job(lifecycle):
    (lifecycle.home / "base-plan.json").write_text(json.dumps({"items": [{
        "kind": "RoleBinding",
        "metadata": {"name": "shared-hermes-sandbox", "namespace": lifecycle.namespace},
        "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole",
                    "name": "agentsee-sandbox-runtime"},
    }]}))


def test_job_profile_replaces_once_without_scaling_down(sandbox, monkeypatch):
    lifecycle, state, pod = sandbox
    _enroll_job(lifecycle)
    deleted = []

    def delete(argv, **kwargs):
        assert argv[1:3] == ["delete", "--raw"]
        options = json.loads(kwargs["input"])
        assert options == {"apiVersion": "v1", "kind": "DeleteOptions",
                           "preconditions": {"uid": state["pod"]["metadata"]["uid"]}}
        deleted.append(options["preconditions"]["uid"])
        state["pod"] = pod("replacement")
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr("tools.environments.kubernetes_lifecycle.subprocess.run", delete)
    now = time.time()
    monkeypatch.setattr("tools.environments.kubernetes_lifecycle.time.time", lambda: now)
    with lifecycle.active() as (identity, _):
        assert identity["uid"] == "generation-1"
    if lifecycle.activity.exists():
        _age(lifecycle.activity, 310)
    now += 310
    assert lifecycle.stop_if_idle()
    assert state["scales"] == [1]
    assert lifecycle.identity()["uid"] == "replacement"
    for _ in range(2):
        now += 310
        assert not lifecycle.stop_if_idle()
    assert deleted == ["generation-1"]


@pytest.fixture
def managed_sandbox(sandbox, monkeypatch):
    lifecycle, state, pod = sandbox
    _enroll_job(lifecycle)
    now = [time.time()]
    monkeypatch.setattr("tools.environments.kubernetes_lifecycle.time.time", lambda: now[0])
    return lifecycle, state, pod, now


def test_replacing_fences_old_uid_through_absent_pending_and_old_container(managed_sandbox, monkeypatch):
    lifecycle, state, pod, now = managed_sandbox
    with lifecycle.active() as (identity, _):
        old = identity["uid"]
    old_pod = state["pod"]
    replacements = []

    def delete(*args, **kwargs):
        replacements.append(json.loads(kwargs["input"])["preconditions"]["uid"])
        assert lifecycle._read_idle().phase == "replacing"
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr("tools.environments.kubernetes_lifecycle.subprocess.run", delete)
    now[0] += 301
    assert lifecycle.stop_if_idle()
    with pytest.raises(EnvironmentConnectionError, match="being replaced"):
        lifecycle.identity()

    terminating = pod(old)
    terminating["metadata"]["deletionTimestamp"] = "now"
    pending = pod("next")
    pending["status"]["conditions"][0]["status"] = "False"
    stale_container = pod("next")
    stale_container["status"]["containerStatuses"] = old_pod["status"]["containerStatuses"]
    reads = iter((old_pod, terminating, {}, pending, stale_container, pod("next")))
    monkeypatch.setattr(lifecycle, "_pod", lambda: next(reads))
    with lifecycle.active() as (identity, _):
        assert identity["uid"] == "next"
        assert not lifecycle.stop_if_idle()
    assert replacements == [old]
    assert lifecycle._read_idle().phase == "armed"


@pytest.mark.parametrize("result", ["NotFound", "Conflict", "timeout"])
def test_delete_outcome_is_reconciled_after_api_already_changed_uid(managed_sandbox, monkeypatch, result):
    import subprocess

    lifecycle, state, pod, now = managed_sandbox
    with lifecycle.active():
        pass
    old_uid = state["pod"]["metadata"]["uid"]
    attempts = []

    def delete(argv, **kwargs):
        attempts.append(json.loads(kwargs["input"])["preconditions"]["uid"])
        state["pod"] = pod("external")
        if result == "timeout":
            raise subprocess.TimeoutExpired(argv, 1)
        return SimpleNamespace(returncode=1, stderr=f"Error from server ({result}): synthetic")

    monkeypatch.setattr("tools.environments.kubernetes_lifecycle.subprocess.run", delete)
    now[0] += 301
    assert not lifecycle.stop_if_idle()
    assert lifecycle._read_idle().phase == "replacing"
    lifecycle = _restart(lifecycle, monkeypatch)
    assert not lifecycle.stop_if_idle()
    assert lifecycle._read_idle().phase == "disarmed"
    assert attempts == [old_uid]
    assert state["scales"] == [1]


def _restart(lifecycle, monkeypatch):
    restarted = SandboxLifecycle(lifecycle.home, lifecycle.executable, lifecycle.namespace, lifecycle.idle_seconds)
    for method in ("_scale", "_set_scale", "_pod"):
        monkeypatch.setattr(restarted, method, getattr(lifecycle, method))
    return restarted


def test_uncertain_delete_reissues_only_original_uid_after_backoff(managed_sandbox, monkeypatch):
    import subprocess

    lifecycle, state, pod, now = managed_sandbox
    with lifecycle.active():
        pass
    calls = []

    def delete(argv, **kwargs):
        calls.append(json.loads(kwargs["input"])["preconditions"]["uid"])
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(argv, 1)
        state["pod"] = pod("replacement")
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr("tools.environments.kubernetes_lifecycle.subprocess.run", delete)
    now[0] += 301
    assert not lifecycle.stop_if_idle()
    lifecycle = _restart(lifecycle, monkeypatch)
    assert not lifecycle.stop_if_idle()
    assert calls == ["generation-1"]
    now[0] += 31
    lifecycle.stop_if_idle()
    lifecycle.stop_if_idle()
    assert calls == ["generation-1", "generation-1"]
    assert lifecycle._read_idle().phase == "disarmed"


def test_forbidden_delete_keeps_armed_but_allows_real_use(managed_sandbox, monkeypatch, caplog):
    lifecycle, _, _, now = managed_sandbox
    with lifecycle.active() as (old, _):
        pass
    calls = []

    def delete(*args, **kwargs):
        calls.append(kwargs["input"])
        return SimpleNamespace(returncode=1, stderr="(Forbidden) sentinel-secret")

    monkeypatch.setattr("tools.environments.kubernetes_lifecycle.subprocess.run", delete)
    now[0] += 301
    assert not lifecycle.stop_if_idle()
    assert not lifecycle.stop_if_idle()
    assert len(calls) == 1 and "sentinel-secret" not in caplog.text
    assert lifecycle._read_idle().phase == "armed"
    with lifecycle.active() as (current, _):
        assert current == old
    assert not lifecycle.stop_if_idle()


def test_corrupt_idle_refuses_auto_delete(managed_sandbox, monkeypatch):
    lifecycle, _, _, now = managed_sandbox
    with lifecycle.active():
        pass
    lifecycle.idle.write_text("{")
    now[0] += 301
    with pytest.raises(EnvironmentConnectionError, match="Invalid Kubernetes sandbox idle state"):
        lifecycle.stop_if_idle()


def test_turn_pins_hold_between_calls_and_only_for_own_profile(managed_sandbox, monkeypatch, tmp_path):
    from contextvars import copy_context

    from tools.environments.kubernetes_pins import sandbox_pin_scope

    lifecycle, _, _, now = managed_sandbox
    neighbour_home = tmp_path / ("env_" + "b" * 32)
    neighbour_home.mkdir()
    neighbour = SandboxLifecycle(neighbour_home, lifecycle.executable, "agentsee-a-" + "b" * 32, 300)
    _enroll_job(neighbour)
    neighbour_state = {"pod": {
        "metadata": {"namespace":neighbour.namespace, "name":"sandbox-0", "uid":"neighbour",
                     "ownerReferences":[{"apiVersion":"apps/v1","kind":"StatefulSet","name":"sandbox","controller":True}]},
        "status": lifecycle._pod().get("status", {}),
    }}
    with lifecycle.active():
        pass
    neighbour_state["pod"]["status"] = lifecycle._pod()["status"]
    monkeypatch.setattr(neighbour, "_pod", lambda: neighbour_state["pod"])
    monkeypatch.setattr(neighbour, "_scale", lambda: (1, "1"))
    with neighbour.active():
        pass
    deletes = []
    monkeypatch.setattr("tools.environments.kubernetes_lifecycle.subprocess.run", lambda argv, **_:
                        deletes.append(argv[3]) or SimpleNamespace(returncode=0, stderr=""))

    def command():
        with lifecycle.active():
            pass

    monkeypatch.setenv("HERMES_HOME", str(lifecycle.home))
    with sandbox_pin_scope(independent=True):
        with ThreadPoolExecutor(max_workers=1) as worker:
            worker.submit(copy_context().run, command).result(timeout=3)
        now[0] += 301
        assert not lifecycle.stop_if_idle()
        assert neighbour.stop_if_idle()
        assert deletes == [neighbour.pod_path]
    assert not lifecycle.stop_if_idle()
    now[0] += 301
    assert lifecycle.stop_if_idle()


def test_posix_reaper_cannot_replace_a_live_pin_and_process_death_releases_it(managed_sandbox, monkeypatch):
    import select
    import subprocess

    lifecycle, _, _, now = managed_sandbox
    with lifecycle.active():
        pass
    child = subprocess.Popen(
        [sys.executable, "-c", """
import fcntl, sys
from pathlib import Path
from tools.environments.kubernetes_lifecycle import SandboxLifecycle
home, namespace = sys.argv[1:]
owner = SandboxLifecycle(Path(home), 'kubectl', namespace, 300)
with owner._lock('active.lock', fcntl.LOCK_SH):
    print('pinned', flush=True)
    sys.stdin.read()
""", str(lifecycle.home), lifecycle.namespace],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert select.select([child.stdout], [], [], 5)[0]
        assert child.stdout.readline() == "pinned\n"
        now[0] += 301
        assert not lifecycle.stop_if_idle()
    finally:
        child.kill()
        child.communicate(timeout=5)
    attempted = []
    monkeypatch.setattr("tools.environments.kubernetes_lifecycle.subprocess.run", lambda argv, **kwargs:
                        attempted.append(argv[3]) or SimpleNamespace(returncode=0, stderr=""))
    assert lifecycle.stop_if_idle()
    assert attempted == [lifecycle.pod_path]


def test_desktop_and_browser_recover_as_pn_after_exec_failure(tmp_path, monkeypatch):
    from subprocess import CompletedProcess
    from tools.bot_desktop import sandbox_host as host
    from tools.environments.kubernetes import KubernetesEnvironment

    env = KubernetesEnvironment.__new__(KubernetesEnvironment)
    env.kubernetes_identity = {"uid": "pod-a"}
    marker = tmp_path / "sandbox.json"
    monkeypatch.setattr(host, "_marker", lambda: marker)
    monkeypatch.setattr(env, "get_temp_dir", lambda: "/tmp")
    monkeypatch.setattr("tools.bot_desktop.browser_memory.configure", lambda _: True)
    launches = []
    probes = []

    def execute(env, argv, *, user=None, **kwargs):
        if argv[0] == "id":
            return CompletedProcess(argv, 1, b"", b"pod not ready")
        if argv == ["bash", "-s"]:
            launches.append((user, kwargs["child_env"]["HERMES_BD_CONFIG_HOME"]))
            if len(launches) == 1:
                return CompletedProcess(argv, 1, b"", b"exec failed")
            return CompletedProcess(argv, 0, b"DISPLAY=:20\n", b"")
        probes.append(user)
        if len(probes) == 1:
            return CompletedProcess(argv, 0, b"/root\n/opt/chrome", b"")
        if len(probes) == 2:
            return CompletedProcess(argv, 1, b"", b"pod not ready")
        return CompletedProcess(argv, 0, b"/home/pn\n/opt/chrome", b"")

    monkeypatch.setattr(host.streams, "run_in", execute)
    monkeypatch.setattr(host.streams, "probe_in", lambda *a, **kw: CompletedProcess([], 1, b"", b""))
    with pytest.raises(RuntimeError, match="Chromium"):
        host.chromium_executable(env)
    assert host.chromium_executable(env) == "/opt/chrome"
    assert probes == ["pn", "pn", "pn"]
    assert host.browser_profile_dir(env) == "/home/pn/.hermes/bot-desktop/browser-profile"
    with pytest.raises(RuntimeError, match="exec failed"):
        host.start(env, "default", geometry="1440x900")
    assert not marker.exists()
    assert host.start(env, "default", geometry="1440x900")["DISPLAY"] == ":20"
    assert launches == [("pn", "/home/pn/.hermes/bot-desktop/config/default")] * 2


def test_display_start_arms_without_frames_or_human_lease(managed_sandbox, monkeypatch):
    from tools.bot_desktop import runtime
    from tools.bot_desktop.placement import Placement
    from tui_gateway.methods_display import _display_snapshot

    lifecycle, state, _, now = managed_sandbox
    monkeypatch.setenv("HERMES_HOME", str(lifecycle.home))
    monkeypatch.setattr(runtime.placement, "resolve", lambda: Placement("terminal", "kubernetes"))
    monkeypatch.setattr("tools.environments.network_transport.on_demand_sandbox_lifecycle", lambda: lifecycle)

    def start(wait_seconds, **kwargs):
        assert lifecycle.current_admission()[0]["uid"] == "generation-1"
        assert state["scales"] == [1]
        assert not lifecycle.stop_if_idle()
        return runtime.DesktopStatus(profile="default", supported=True, installed=True, missing=[], running=True,
                                     pid=None, display=":20", socket=None, geometry="1440x900", install_command=None,
                                     browser=None, placement="terminal:kubernetes")

    monkeypatch.setattr(runtime, "_launch_sandbox_desktop", start)
    assert not lifecycle.stop_if_idle()
    snapshot = _display_snapshot(runtime.start())
    assert snapshot["sandbox_generation"] == "generation-1|containerd://generation-1"
    assert snapshot["running"]
    assert lifecycle._read_idle().phase == "armed"
    assert lifecycle._read_idle().last_used_at == now[0]


def test_background_jobs_defer_reaper_when_api_cannot_confirm_completion(managed_sandbox, monkeypatch):
    from dataclasses import asdict

    from tools.process_registry_kubernetes import SandboxJob

    lifecycle, _, _, now = managed_sandbox
    with lifecycle.active() as (identity, _):
        job = SandboxJob("proc_0123456789ab", identity["uid"], identity["container_id"],
                         "/tmp/hermes_bg_proc_0123456789ab", {})  # no-tmp: ok — sandbox process record
        lifecycle._write_private_json(lifecycle.root / job.path, asdict(job))

    def unknown(*args):
        raise EnvironmentConnectionError("API unavailable")

    monkeypatch.setattr(SandboxJob, "probe", unknown)
    now[0] += 310
    assert not lifecycle.stop_if_idle()
    assert (lifecycle.root / job.path).exists()
    monkeypatch.setattr(SandboxJob, "probe", lambda *_: {"running": False})
    assert not lifecycle.stop_if_idle()
    assert lifecycle._read_idle().last_used_at == now[0]
    assert not (lifecycle.root / job.path).exists()


@pytest.mark.parametrize("async_mode", [False, True])
def test_http_keepalive_pins_each_request_and_replaces_the_pool_on_new_uid(
        managed_sandbox, monkeypatch, async_mode):
    import asyncio
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    import httpx

    from tools.environments import network_transport
    from tools.environments.kubernetes import KubernetesEnvironment

    lifecycle, state, pod, now = managed_sandbox
    monkeypatch.setenv("HERMES_HOME", str(lifecycle.home))
    monkeypatch.setattr("tools.environments.kubernetes.locate_command",
                        lambda _: SimpleNamespace(command=(lifecycle.executable,)))
    env = KubernetesEnvironment(lifecycle.namespace, "sandbox-0", "sandbox", idle_seconds=300)
    env.lifecycle = lifecycle
    monkeypatch.setattr(network_transport, "sandbox_environment", lambda: env)
    connections, requests = [], []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def do_GET(self):
            requests.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    def delete(*args, **kwargs):
        state["pod"] = pod("generation-2")
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr("tools.environments.kubernetes_lifecycle.subprocess.run", delete)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()

        def route(target, *_args, **_kwargs):
            connections.append(target.kubernetes_identity["uid"])
            return server.server_port

        monkeypatch.setattr(network_transport.streams, "forward_port", route)
        adapter = network_transport.http_transport(httpx, async_mode=async_mode)
        url = "http://sandbox-http.test"

        def assert_busy():
            assert lifecycle._read_idle().phase == "armed"
            now[0] += 301
            assert not lifecycle.stop_if_idle()

        def retire():
            assert connections == ["generation-1"]  # Second HTTP request reused the TCP connection.
            assert lifecycle._read_idle().last_used_at == now[0]
            now[0] += 301
            assert lifecycle.stop_if_idle()  # The idle TCP connection holds no flock.

        async def run_async():
            async with httpx.AsyncClient(transport=adapter, trust_env=False) as client:
                assert (await client.get(url + "/one")).text == "ok"
                async with client.stream("GET", url + "/two") as response:
                    assert_busy()
                    assert await response.aread() == b"ok"
                retire()
                assert (await client.get(url + "/three")).text == "ok"

        def run_sync():
            with httpx.Client(transport=adapter, trust_env=False) as client:
                assert client.get(url + "/one").text == "ok"
                with client.stream("GET", url + "/two") as response:
                    assert_busy()
                    assert response.read() == b"ok"
                retire()
                assert client.get(url + "/three").text == "ok"

        try:
            if async_mode:
                asyncio.run(run_async())
            else:
                run_sync()
        finally:
            server.shutdown()
            worker.join(timeout=3)

    assert requests == ["/one", "/two", "/three"]
    assert connections == ["generation-1", "generation-2"]


def test_cold_wake_retries_scale_with_the_observed_resource_version(managed_sandbox, monkeypatch):
    lifecycle, state, _, _ = managed_sandbox
    update = lifecycle._set_scale
    versions = []

    def conflict_or_write(replicas, version):
        versions.append(version)
        if len(versions) == 1:
            state["version"] += 1
            raise EnvironmentConnectionError("Stale Scale resourceVersion")
        update(replicas, version)

    monkeypatch.setattr(lifecycle, "_set_scale", conflict_or_write)
    assert not lifecycle.stop_if_idle()
    with lifecycle.active():
        assert state["scales"] == [1]
    assert versions == ["0", "1"]


@pytest.mark.parametrize(("profile", "workload", "idle_seconds", "managed"), [
    ("mike", "sandbox", 300, True),
    ("env_" + "a" * 32, "agy-a", 300, False),
    ("env_" + "a" * 32, "agy-b", 300, False),
    ("env_" + "a" * 32, "sandbox", 0, False),
    ("env_" + "a" * 32, "sandbox", 300, True),
])
def test_only_job_enrolled_sandbox_uses_recreate(tmp_path, monkeypatch, profile, workload, idle_seconds, managed):
    home = tmp_path / profile
    home.mkdir()
    if profile == "mike":
        monkeypatch.setenv("AGENTSEE_EXTRA_ALLOWED_NAMESPACES", "agentsee-mike")
        namespace = "agentsee-mike"
    else:
        monkeypatch.delenv("AGENTSEE_EXTRA_ALLOWED_NAMESPACES", raising=False)
        namespace = "agentsee-a-" + profile[4:]
    lifecycle = SandboxLifecycle(home, "kubectl", namespace, idle_seconds, workload=workload)
    assert not lifecycle.recreates_pod
    _enroll_job(lifecycle)
    assert lifecycle.recreates_pod is managed


def test_legacy_namespace_rejected_without_extra_allowed_namespaces(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENTSEE_EXTRA_ALLOWED_NAMESPACES", raising=False)
    home = tmp_path / "mike"
    home.mkdir()
    with pytest.raises(ValueError, match="managed profile namespace"):
        SandboxLifecycle(home, "kubectl", "agentsee-mike", 300)


def test_bound_rfb_input_cannot_enter_replacing_generation(managed_sandbox, monkeypatch):
    lifecycle, _, _, now = managed_sandbox
    with lifecycle.active() as (identity, _):
        pass
    now[0] += 301
    with lifecycle.pin_live_stream(identity["uid"], identity["container_id"]) as pin:
        assert not lifecycle.stop_if_idle()
        lifecycle.record_activity(*pin)
        lifecycle._finish(pin[0])
    assert not lifecycle.stop_if_idle()
    monkeypatch.setattr("tools.environments.kubernetes_lifecycle.subprocess.run",
                        lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stderr=""))
    now[0] += 301
    assert lifecycle.stop_if_idle()
    with pytest.raises(EnvironmentConnectionError, match="stream generation changed"):
        with lifecycle.pin_live_stream(identity["uid"], identity["container_id"]):
            pytest.fail("the old WebSocket must not dispatch input once replacement is reserved")


@pytest.fixture
def managed_environment(managed_sandbox, monkeypatch):
    from tools.environments import kubernetes

    lifecycle, _, _, _ = managed_sandbox
    monkeypatch.setenv("HERMES_HOME", str(lifecycle.home))
    monkeypatch.setattr(kubernetes, "locate_command", lambda _: SimpleNamespace(command=[lifecycle.executable]))
    monkeypatch.setattr("tools.environments.kubernetes_lifecycle.SandboxLifecycle", lambda *_: lifecycle)

    def environment(*, probe_only=False):
        return kubernetes.KubernetesEnvironment(lifecycle.namespace, "sandbox-0", "sandbox",
                                                 idle_seconds=300, probe_only=probe_only)
    return environment


def test_terminal_foreground_keeps_result_and_never_replays_after_idle_write_fails(
        managed_sandbox, managed_environment, monkeypatch, caplog):
    from tools import terminal_tool
    from tools.environments.base import BaseEnvironment

    lifecycle, _, _, _ = managed_sandbox
    effects = []
    command = "synthetic high-impact command"
    env = managed_environment()

    def execute(self, submitted, cwd, **kwargs):
        effects.append(submitted)
        return {"returncode": 0, "output": "effect committed"}

    write = lifecycle._write_idle
    failed = []

    def fail_one_completion(state):
        if effects and not failed:
            failed.append(True)
            raise OSError(command)
        write(state)

    monkeypatch.setattr(BaseEnvironment, "execute", execute)
    monkeypatch.setattr(lifecycle, "_write_idle", fail_one_completion)
    monkeypatch.setattr(terminal_tool, "finalize_foreground_result", lambda **kw: json.dumps(kw["result"]))
    monkeypatch.setattr(terminal_tool.time, "sleep", lambda _: None)
    plan = terminal_tool._ExecPlan({}, "kubernetes", "foreground", "", "/workspace", None, 10)
    result = terminal_tool._run_foreground(
        command, env, plan, task_id=None, session_id=None, session_key="round-two",
        workdir=None, approval_note=None, clear_interrupt=False, metered=False,
    )

    assert failed
    assert effects == [command]
    assert json.loads(result) == {"returncode": 0, "output": "effect committed"}
    assert command not in caplog.text


def test_reaper_releases_transition_lock_if_desktop_lease_is_busy(managed_sandbox, monkeypatch):
    import fcntl

    lifecycle, state, pod, now = managed_sandbox
    home = str(lifecycle.home)
    with lifecycle.active():
        pass
    grant = lease.acquire("viewer", profile_key=home)
    monkeypatch.setattr("tools.environments.kubernetes_lifecycle.subprocess.run",
                        lambda *_a, **_kw: SimpleNamespace(returncode=0, stderr=""))
    now[0] += 301
    assert lifecycle.stop_if_idle()
    state["pod"] = pod("replacement")

    with ThreadPoolExecutor(max_workers=1) as worker:
        with lease._locked(lease._path(home)):
            assert worker.submit(lifecycle.stop_if_idle).result(timeout=1) is False
            assert lifecycle._read_idle().phase == "replacing"
            with lifecycle._lock("transition.lock", fcntl.LOCK_EX | fcntl.LOCK_NB):
                assert lifecycle._read_idle().uid != "replacement"
    assert not lifecycle.stop_if_idle()
    assert lifecycle._read_idle().phase == "disarmed"
    assert lifecycle._read_idle().uid == "replacement"
    current = lease.get(home)
    assert current.holder == lease.AGENT and current.epoch > grant.epoch


@pytest.mark.parametrize("replace_uid", [True, False], ids=["different-pod", "same-pod-new-container"])
def test_late_stream_activity_cannot_overwrite_the_current_generation(managed_sandbox, replace_uid):
    lifecycle, state, pod, now = managed_sandbox
    with lifecycle.active() as (old, _):
        pass
    with lifecycle.pin_live_stream(old["uid"], old["container_id"]) as late:
        state["pod"] = pod("replacement" if replace_uid else old["uid"])
        state["pod"]["status"]["containerStatuses"][0]["containerID"] = "containerd://new-container"
        now[0] += 10
        with lifecycle.active():
            pass
        armed = lifecycle._read_idle()
        assert armed.phase == "armed" and armed.container_id == "containerd://new-container"
        now[0] += 15
        assert not lifecycle.record_activity(*late)
        assert lifecycle._read_idle() == armed


@pytest.mark.asyncio
async def test_mcp_server_start_reconnects_stdio_after_first_admission_ends(
        managed_sandbox, managed_environment, monkeypatch):
    import asyncio

    from tools.mcp_sandbox_stdio import remote_parameters
    from tools.mcp_tool import MCPServerTask

    lifecycle, state, pod, now = managed_sandbox
    reconnect = asyncio.Event()
    commands = []

    async def run(task, config):
        commands.append(remote_parameters(managed_environment(probe_only=True), config, {})[0])
        task._ready.set()
        await reconnect.wait()
        commands.append(remote_parameters(managed_environment(probe_only=True), config, {})[0])
        assert lifecycle.current_admission() is None

    monkeypatch.setattr(MCPServerTask, "run", run)
    server = MCPServerTask("stdio-after-recycle")
    with lifecycle.active() as (old, _):
        await asyncio.wait_for(server.start({"command": "/usr/bin/server"}), 2)
        assert f'{old["uid"]}|{old["container_id"]}' in commands[0]

    monkeypatch.setattr("tools.environments.kubernetes_lifecycle.subprocess.run",
                        lambda *_a, **_kw: SimpleNamespace(returncode=0, stderr=""))
    now[0] += 301
    assert lifecycle.stop_if_idle()
    state["pod"] = pod("replacement")
    assert not lifecycle.stop_if_idle()
    reconnect.set()
    await asyncio.wait_for(server._task, 2)
    assert "replacement|containerd://replacement" in commands[1]
    assert lifecycle._read_idle().phase == "disarmed"


def test_turn_release_touches_the_latest_container_in_the_same_pod(managed_sandbox, monkeypatch):
    from tools.environments.kubernetes_pins import sandbox_pin_scope

    lifecycle, state, _, now = managed_sandbox
    monkeypatch.setenv("HERMES_HOME", str(lifecycle.home))
    with sandbox_pin_scope(independent=True):
        with lifecycle.active() as (first, _):
            pass
        now[0] += 30
        state["pod"]["status"]["containerStatuses"][0]["containerID"] = "containerd://new-container"
        with lifecycle.active() as (second, _):
            pass
        assert second["uid"] == first["uid"] and second["container_id"] != first["container_id"]
        now[0] += 301
        assert not lifecycle.stop_if_idle()
        assert lifecycle._read_idle().last_used_at < now[0]
    assert lifecycle._read_idle().last_used_at == now[0]
    assert lifecycle._read_idle().container_id == second["container_id"]
    assert not lifecycle.stop_if_idle()


def test_checkpoint_recovers_live_host_without_log_alongside_sandbox_job(
        managed_sandbox, monkeypatch):
    from dataclasses import asdict

    from tools.process_registry import ProcessRegistry, ProcessSession, _checkpoint_path
    from tools.process_registry_kubernetes import SandboxJob

    lifecycle, _, _, now = managed_sandbox
    monkeypatch.setenv("HERMES_HOME", str(lifecycle.home))
    monkeypatch.setattr("tools.environments.network_transport.on_demand_sandbox_lifecycle", lambda: lifecycle)
    writer = ProcessRegistry()
    host = ProcessSession(id="proc_host", command="host child", pid=os.getpid(),
                          started_at=now[0], task_id="host-task", pid_scope="host")
    sandbox_id = "proc_123456789abc"
    sandbox_session = ProcessSession(id=sandbox_id, command="sandbox child", pid=42,
                                     pid_scope="sandbox", started_at=now[0], task_id="sandbox-task",
                                     watcher_interval=17, watcher_chat_id="room",
                                     notify_on_complete=True, watch_patterns=["complete"])
    writer._running.update({host.id: host, sandbox_id: sandbox_session})
    writer._write_checkpoint()
    with lifecycle.active() as (identity, _):
        job = SandboxJob(sandbox_id, identity["uid"], identity["container_id"],
                         f"/tmp/hermes_bg_{sandbox_id}", dict(
                             command=sandbox_session.command, task_id="sandbox-task", started_at=now[0]))
        lifecycle._write_private_json(lifecycle.root / job.path, asdict(job))

    recovered = ProcessRegistry()
    checkpoint_at_poller_start = []
    monkeypatch.setattr(recovered, "_kubernetes_job_poller", lambda _: checkpoint_at_poller_start.extend(
        json.loads(_checkpoint_path().read_text())))
    assert recovered.recover_from_checkpoint() == 2
    recovered._running[sandbox_id]._reader_thread.join(timeout=2)
    assert {entry["session_id"] for entry in checkpoint_at_poller_start} == {host.id, sandbox_id}
    assert recovered.poll(host.id)["status"] == "running"
    assert not recovered._running[host.id].output_log
    assert recovered._running[sandbox_id].watch_patterns == ["complete"]
    assert recovered.pending_watchers[0]["session_id"] == sandbox_id
    assert recovered.pending_watchers[0]["chat_id"] == "room"
    assert recovered.pending_watchers[0]["notify_on_complete"]
    assert {entry["session_id"] for entry in json.loads(_checkpoint_path().read_text())} == {host.id, sandbox_id}


@pytest.mark.parametrize("returncode", [71, 0], ids=["wrapper-failed", "registration-deadline"])
def test_spawn_without_supervisor_settles_while_turn_pin_is_held(
        managed_sandbox, managed_environment, monkeypatch, tmp_path, returncode):
    import shlex
    import subprocess

    from tools.environments.kubernetes_pins import sandbox_pin_scope
    from tools.process_registry import ProcessRegistry
    from tools.process_registry_kubernetes import SandboxJob, _REMOTE

    lifecycle, _, _, now = managed_sandbox
    env = managed_environment()
    registry = ProcessRegistry()
    modes = []
    token = tmp_path / "remote-token"

    def probe(job, lifecycle, mode):
        modes.append(mode)
        return json.loads(subprocess.check_output([sys.executable, "-c", _REMOTE, mode, str(token)],
                                                  timeout=2))

    poller_started, continue_poller = Event(), Event()

    def sleep(_):
        poller_started.set()
        continue_poller.wait(2)

    monkeypatch.setattr("tools.process_registry_kubernetes.time", SimpleNamespace(
        monotonic=lambda: now[0], sleep=sleep))
    monkeypatch.setattr(env, "execute", lambda *_, **_kw: {"returncode": returncode})
    monkeypatch.setattr(SandboxJob, "probe", probe)
    monkeypatch.setattr(SandboxJob, "output", lambda *_: "")

    with sandbox_pin_scope(independent=True):
        session = registry.spawn_via_env(env, "fixture background", cwd="/workspace")
        if not returncode:
            assert poller_started.wait(2)
        now[0] += 301
        assert not lifecycle.stop_if_idle()
        continue_poller.set()
        if session._reader_thread is not None:
            session._reader_thread.join(3)
        assert session.exited and session.completion_reason == "failed_start"
        assert session.exit_code == (returncode or -1)
        assert modes == (["reconcile"] if returncode else ["poll", "reconcile"])
        assert not (lifecycle.root / session.sandbox_job.path).exists()
        effect = tmp_path / "late-effect"
        subprocess.run([sys.executable, "-c", _REMOTE, "supervise", str(token),
                        "touch " + shlex.quote(str(effect))], check=True, timeout=2)
        assert not effect.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_after_write", [False, True], ids=["api-failure", "cancel-after-write"])
async def test_rfb_activity_survives_temporary_pod_get_failure(managed_sandbox, monkeypatch, cancel_after_write):
    import asyncio

    from hermes_cli.web_routers import display
    from tools.bot_desktop import runtime

    lifecycle, _, _, now = managed_sandbox
    home = str(lifecycle.home)
    with lifecycle.active() as (identity, _):
        pass
    get_pod = lifecycle._pod
    now[0] += 301
    lease.acquire("viewer", profile_key=home)
    marked_input = b"\x04\x01\0\0\0\0\0A"
    handshake = b"RFB 003.008\n\x01\x01"

    async def nothing(*_a, **_kw):
        pass

    class Viewer:
        received = False

        async def receive(self):
            if self.received:
                return {"type": "websocket.disconnect", "code": 1000}
            self.received = True
            return {"type": "websocket.receive", "bytes": handshake + marked_input}

        close = nothing

    def write(frame):
        os.write(pipe_in, frame)
        if cancel_after_write and frame == marked_input:
            bridge.cancel()

    async def open_rfb(*_a, **_kw):
        return asyncio.StreamReader(), SimpleNamespace(
            write=write, drain=nothing, close=lambda: None, wait_closed=nothing,
        ), None

    def unavailable():
        raise EnvironmentConnectionError("temporary API failure")

    monkeypatch.setattr(display, "_open_rfb", open_rfb)
    monkeypatch.setattr(runtime, "managed_sandbox_lifecycle", lambda: lifecycle)
    monkeypatch.setattr(lifecycle, "_pod", unavailable)
    pipe_out, pipe_in = os.pipe()
    bridge = asyncio.create_task(display._bridge(Viewer(), {
        "hermes_home": home, "viewer_id": "viewer",
        "sandbox_generation": f'{identity["uid"]}|{identity["container_id"]}',
    }))
    try:
        if cancel_after_write:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(bridge, 10)
        else:
            await asyncio.wait_for(bridge, 10)
        os.set_blocking(pipe_out, False)
        assert os.read(pipe_out, 4096) == handshake + marked_input
    finally:
        os.close(pipe_in)
        os.close(pipe_out)
    monkeypatch.setattr(lifecycle, "_pod", get_pod)
    deleted = []
    monkeypatch.setattr("tools.environments.kubernetes_lifecycle.subprocess.run", lambda *_a, **_kw:
                        deleted.append(True) or SimpleNamespace(returncode=0, stderr=""))
    assert not lifecycle.stop_if_idle()
    assert not deleted
    assert lifecycle._read_idle().last_used_at == now[0]


@pytest.mark.parametrize("read_failures", [1, 2], ids=["transient", "persistent"])
def test_recovery_read_error_preserves_checkpoint_for_retry(monkeypatch, read_failures):
    from tools.process_registry import ProcessRegistry, ProcessSession, _checkpoint_path

    saved = ProcessRegistry()
    host = ProcessSession(id="proc_host", command="host child", pid=os.getpid(),
                          started_at=time.time(), task_id="host-task", pid_scope="host")
    saved._running[host.id] = host
    saved._write_checkpoint()
    path = _checkpoint_path()
    original = path.read_bytes()
    read_text = Path.read_text
    failed = []

    def read_with_error(self, *args, **kwargs):
        if self == path and len(failed) < read_failures:
            failed.append(True)
            raise OSError("temporary checkpoint read failure")
        return read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_with_error)
    restored = ProcessRegistry()
    count = restored.recover_from_checkpoint()
    assert len(failed) == read_failures
    if read_failures == 2:
        assert count == 0 and path.read_bytes() == original
        count = restored.recover_from_checkpoint()
    assert count == 1
    assert restored.poll(host.id)["status"] == "running"


def test_recovered_handoff_uses_parent_for_cleanup_and_notification(managed_sandbox, managed_environment, monkeypatch):
    from tools.process_registry import ProcessRegistry
    from tools.process_registry_kubernetes import SandboxJob

    lifecycle, _, _, _ = managed_sandbox
    env = managed_environment()
    monkeypatch.setattr("tools.environments.network_transport.on_demand_sandbox_lifecycle", lambda: lifecycle)
    monkeypatch.setattr(env, "execute", lambda *_a, **_kw: {"returncode": 0})
    calls = []

    def probe(job, target, mode):
        calls.append((mode, job.uid))
        return {"running": True, "pending": False, "pid": 51, "code": 0}

    monkeypatch.setattr(SandboxJob, "probe", probe)
    monkeypatch.setattr(ProcessRegistry, "_kubernetes_job_poller", lambda *_: None)
    writer = ProcessRegistry()
    session = writer.spawn_via_env(env, "fixture job", task_id="child-task",
                                   owner_task_id="child", session_key="child-chat")
    session.notify_on_complete = True
    session.watcher_platform, session.watcher_chat_id, session.watcher_interval = "telegram", "parent-room", 17
    assert writer.transfer_ownership(session.id, from_owner="child", to_owner="parent",
                                     to_task_id="parent-task", to_session_key="parent-chat",
                                     note="handoff receipt") is session

    restored = ProcessRegistry()
    assert restored.recover_from_checkpoint() == 1
    assert restored.kill_all(task_id="child") == 0
    recovered = restored.get(session.id)
    assert (recovered.owner_task_id, recovered.task_id, recovered.session_key, recovered.handoff_note) == (
        "parent", "parent-task", "parent-chat", "handoff receipt",
    )
    assert restored.pending_watchers[0]["chat_id"] == "parent-room"
    assert restored.kill_all(task_id="parent") == 1
    assert calls == [("poll", lifecycle._pod()["metadata"]["uid"]), ("kill", lifecycle._pod()["metadata"]["uid"])]
    notice = restored.completion_queue.get_nowait()
    assert (notice["owner_task_id"], notice["task_id"], notice["session_key"], notice["handoff_note"]) == (
        "parent", "parent-task", "parent-chat", "handoff receipt",
    )


def test_foreground_admission_uses_one_ready_budget(managed_sandbox, managed_environment, monkeypatch):
    from tools import terminal_tool
    from tools.environments.base import BaseEnvironment

    _, state, _, now = managed_sandbox
    state["replicas"] = 1
    env = managed_environment()
    elapsed = [0.0]

    def sleep(delay):
        elapsed[0] += delay

    clock = SimpleNamespace(monotonic=lambda: elapsed[0], time=lambda: now[0], sleep=sleep)
    monkeypatch.setattr("tools.environments.kubernetes_lifecycle.time", clock)
    monkeypatch.setattr(terminal_tool, "time", clock)
    monkeypatch.setattr(BaseEnvironment, "execute", lambda *_a, **_kw: pytest.fail("unready pod dispatched"))
    plan = terminal_tool._ExecPlan({}, "kubernetes", "foreground", "", "/workspace", None, 10)
    result = terminal_tool._run_foreground(
        "fixture command", env, plan, task_id=None, session_id=None, session_key="ready-budget",
        workdir=None, approval_note=None, clear_interrupt=False, metered=False,
    )
    assert json.loads(result)["error"]
    assert elapsed[0] == 120
