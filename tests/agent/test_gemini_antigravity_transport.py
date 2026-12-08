"""Run the product Antigravity adapter against deterministic POSIX children only."""
from importlib import import_module
import json
import signal
import subprocess
import sys
from types import SimpleNamespace

import pytest

from hermes_runtime.standalone import agy_runtime
from agent.agy_turn import acp_turn_scope, compaction_client_scope
from hermes_runtime.standalone.agy_slot import request_frame
from hermes_runtime.workspace.transport import profile_scope
from providers import agy_process
from providers.agy_catalog import Catalog
from providers.agy_policy import AgyError, PROMPT_LIMIT, PROVIDER
from providers.agy_process import communicate
from tests.agent.agy_fixture import spawn, spawn_acp

MODEL = "gemini-4-hydrogen"  # a non-default entry of the fixture catalog

pytestmark = pytest.mark.platforms("posix")

AGY = import_module("plugins.model-providers.gemini-antigravity")
SCHEMA = {"type": "object", "properties": {"text": {"type": "string", "maxLength": 64}},
          "required": ["text"], "additionalProperties": False}
TOOLS = [{"type": "function", "function": {"name": "fixture_echo", "parameters": SCHEMA}}]
MESSAGES = [{"role": "user", "content": "echo ☃"}]


class Authority:
    def __init__(self, home, steps):
        self.home, self.steps = home, steps
        self.processes, self.withdrawals = [], []

    def active(self, home):
        return "fixture-generation" if home == self.home and not self.withdrawals else None

    def spawn(self, home, generation, operation, prompt):
        assert self.active(home) == generation == "fixture-generation" and operation == "inference"
        child = spawn_acp(home, self.steps, prompt)
        self.processes.append(child)
        return child

    def withdraw(self, home, generation, reason):
        self.withdrawals.append((home, generation, reason))

    def models(self, home, generation):
        assert self.active(home) == generation
        return fixture_catalog()


def fixture_catalog():
    """The ACP fixture account's catalog, parsed by the real worker."""
    from hermes_runtime.standalone.agy_acp_worker import model_catalog
    from tests.agent.agy_acp_fixture import config_options

    models, default = model_catalog(config_options())
    return Catalog(tuple(models.items()), default)


def client(tmp_path, monkeypatch, *steps):
    authority = Authority(tmp_path, steps)
    monkeypatch.setattr(agy_runtime, "admit", lambda *_: authority)
    return authority, agy_runtime.profile_for(tmp_path).create_client(cancelled=lambda: False)


def test_final_chunk_and_worker_cleanup(tmp_path, monkeypatch):
    authority, provider = client(tmp_path, monkeypatch, ("ok", '{"type":"final","answer":"Ответ ☃ "}'))
    with acp_turn_scope():
        chunks = list(provider.create(model=MODEL, messages=MESSAGES, stream=True))
    assert len(chunks) == 1 and chunks[0].choices[0].delta.content == "Ответ ☃ "
    proc, = authority.processes
    assert proc.returncode is not None and proc.stdout.closed and proc.stderr.closed


def test_provider_error_keeps_redacted_acp_diagnostics(tmp_path, monkeypatch, caplog):
    authority, provider = client(tmp_path, monkeypatch, ("error-diagnostics", ""))
    with acp_turn_scope(), pytest.raises(AgyError) as failure:
        provider.create(model=MODEL, messages=MESSAGES)
    assert failure.value.code == "transport" and not authority.withdrawals
    assert "deadline" not in str(failure.value) and "connection reset" not in str(failure.value)
    assert "detail='Provider deadline exceeded" in caplog.text
    assert "stderr='Upstream connection reset" in caplog.text
    for sensitive in ("fixture-oauth-code", "fixture-access-token", "qa.fixture@example.test"):
        assert sensitive not in caplog.text
    proc, = authority.processes
    assert proc.returncode is not None and proc.stdout.closed and proc.stderr.closed


def test_compaction_keeps_its_profile_and_leaves_a_pending_tool_round_open(tmp_path, monkeypatch):
    from agent.auxiliary_client import call_llm

    left_home, right_home = tmp_path / "left", tmp_path / "right"
    left_home.mkdir()
    right_home.mkdir()
    tool = {"type": "tool_call", "id": "echo-1", "name": "fixture_echo", "arguments": {"text": "left"}}
    left = Authority(left_home, (("ok", json.dumps(tool)), ("canonical-followup", "left")))
    right = Authority(right_home, (("ok", '{"type":"final","answer":"Right profile summary."}'),))
    authorities = {left_home: left, right_home: right}
    monkeypatch.setattr(agy_runtime, "admit", lambda home, _: authorities[home])
    left_client = agy_runtime.profile_for(left_home).create_client(cancelled=lambda: False)
    right_client = agy_runtime.profile_for(right_home).create_client(cancelled=lambda: False)
    left_agent = SimpleNamespace(provider=PROVIDER, model=MODEL, client=left_client)
    right_agent = SimpleNamespace(provider=PROVIDER, model="gemini-4-neon", client=right_client)
    route = {"provider": PROVIDER, "model": right_agent.model}
    route_info = {}

    with profile_scope(left_home), acp_turn_scope(), compaction_client_scope(left_agent):
        proposed = left_client.create(model=MODEL, messages=MESSAGES, tools=TOOLS).choices[0].message
        pending, = proposed.tool_calls
        child, = left.processes
        with profile_scope(right_home):
            with pytest.raises(AgyError) as failure:
                call_llm(task="compression", main_runtime={"provider": PROVIDER, "model": MODEL}, messages=MESSAGES)
            assert failure.value.code == "unavailable"
            with compaction_client_scope(right_agent):
                summary = call_llm(task="compression", main_runtime=route, messages=MESSAGES, route_info=route_info)
        assert summary.choices[0].message.content == "Right profile summary."
        assert route_info["model"] == right_agent.model and route_info["provider"] == PROVIDER
        assert child.poll() is None
        result = left_client.create(model=MODEL, tools=TOOLS, messages=[
            *MESSAGES, proposed.model_dump(),
            {"role": "tool", "tool_call_id": pending.id, "content": '{"text": "left"}'},
        ])

    assert result.choices[0].message.content == "Проверено ☃"
    assert left.processes == [child] and child.poll() is not None
    assert len(right.processes) == 1 and right.processes[0].poll() is not None


@pytest.mark.parametrize(("mode", "code"), [
    ("partial", "transport"), ("containment", "containment"), ("error", "transport"), ("nonzero", "transport"),
])
def test_rejects_ambiguous_or_unsafe_subprocess(tmp_path, monkeypatch, mode, code):
    authority, provider = client(tmp_path, monkeypatch, (mode, '{"type":"final","answer":"unpublished"}'))
    with acp_turn_scope(), pytest.raises(AgyError) as failure:
        provider.create(model=MODEL, messages=MESSAGES)
    assert failure.value.code == code and "unpublished" not in str(failure.value)
    assert len(authority.processes) == 1 and authority.processes[0].returncode is not None
    if code == "containment":
        assert authority.withdrawals == [(tmp_path, "fixture-generation", code)]
        with acp_turn_scope(), pytest.raises(AgyError, match="Connect"):
            provider.create(model=MODEL, messages=MESSAGES)
    else:
        assert not authority.withdrawals


def test_route_closure_reason_survives_an_incomplete_withdrawal(tmp_path, monkeypatch):
    authority, provider = client(tmp_path, monkeypatch, ("containment", '{"type":"final","answer":"unpublished"}'))

    def withdraw(home, generation, reason):
        authority.withdrawals.append((home, generation, reason))
        raise AgyError("busy")  # e.g. a prepare owns the slot; the binding is already gone

    monkeypatch.setattr(authority, "withdraw", withdraw)
    with acp_turn_scope(), pytest.raises(AgyError) as failure:
        provider.create(model=MODEL, messages=MESSAGES)
    assert failure.value.code == "containment"
    assert authority.withdrawals == [(tmp_path, "fixture-generation", "containment")]


@pytest.mark.parametrize("response", ['{"type":"final","answer":"x","answer":"y"}',
    '{"type":"final","answer":"x"} trailing',
    '{"type":"tool_call","id":"step","name":"unknown","arguments":{"text":"x"}}',
    '{"type":"tool_call","id":"step","name":"fixture_echo","arguments":{"text":5}}',
    '{"type":"tool_call","id":"step","name":"fixture_echo","arguments":{"text":"x","extra":true}}',
    '{"type":"tool_call","id":"call_","name":"fixture_echo","arguments":{"text":"x"}}',
    '{"type":"tool_call","id":"fc_1","name":"fixture_echo","arguments":{"text":"x"}}'])
def test_response_shape_and_same_catalog_schema(tmp_path, monkeypatch, response):
    _, provider = client(tmp_path, monkeypatch, ("ok", response))
    with acp_turn_scope(), pytest.raises(AgyError) as failure:
        provider.create(model=MODEL, messages=MESSAGES, tools=TOOLS)
    assert failure.value.code == "protocol"


def test_reject_input_without_spawn_and_do_not_offer_remote_ref(tmp_path, monkeypatch):
    authority, provider = client(tmp_path, monkeypatch)
    for kwargs in ({"response_format": {}}, {"messages": [{"role": "user", "content": [{"type": "image_url"}]}]},
                   {"messages": [{"role": "user", "content": "x" * PROMPT_LIMIT}]}):
        with acp_turn_scope(), pytest.raises(AgyError):
            provider.create(**({"model": MODEL, "messages": MESSAGES} | kwargs))
    assert authority.processes == []
    prompt, validators = AGY.prepare(MESSAGES, [{"type": "function", "function": {"name": "fixture_echo",
                                       "parameters": {"$ref": "https://fixture.invalid/schema"}}}], model=MODEL)
    assert not validators and "fixture_echo" not in prompt


def test_supervisor_bounded_end_and_descriptor_cleanup(tmp_path):
    proc = spawn(tmp_path, "tree")
    with pytest.raises(AgyError) as timeout:
        communicate(proc, lambda _: None, timeout=0.3, cancelled=lambda: False)
    assert timeout.value.code == "transport"
    assert proc.returncode is not None and proc.stdout.closed and proc.stderr.closed
    proc = spawn(tmp_path, "tree")
    with pytest.raises(AgyError) as cancel:
        communicate(proc, lambda _: None, timeout=125, cancelled=lambda: True)
    assert cancel.value.code == "cancelled"
    assert proc.returncode is not None and proc.stdout.closed and proc.stderr.closed


@pytest.mark.parametrize(("term_error", "exit_race"), [
    (None, ProcessLookupError), (None, PermissionError), (PermissionError, ProcessLookupError),
])
def test_stop_reaps_leader_when_process_group_disappears(monkeypatch, term_error, exit_race):
    child = SimpleNamespace(pid=123, returncode=None)
    group_checks = iter((exit_race, ProcessLookupError))

    def reap(*, timeout):
        child.returncode = 0

    def signal_group(group, sig):
        assert group == child.pid
        if sig == signal.SIGTERM and term_error is not None:
            raise term_error
        if sig == 0:
            # The child exited after poll() but before the group check.
            raise next(group_checks)

    child.poll = lambda: child.returncode
    child.wait = reap
    monkeypatch.setattr(agy_process.os, "killpg", signal_group)

    agy_process.stop(child)
    assert child.returncode == 0


def test_framed_login_sends_one_code_while_the_worker_lease_stays_open():
    remote = (
        "import select, sys; pipe = sys.stdin.buffer; pipe.read(int(pipe.read(8))); "
        "assert pipe.readline() == b'fixture-code\\n'; "
        "assert not select.select([pipe], [], [], 0)[0]; print('code received', flush=True)"
    )
    child = subprocess.Popen([sys.executable, "-I", "-c", remote], start_new_session=True,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    child.agy_request_frame = request_frame("login")
    received = bytearray()
    rc, diagnostics = communicate(child, received.extend, timeout=2, cancelled=lambda: False,
                                  input_data=lambda: b"fixture-code\n")
    assert rc == 0 and not diagnostics and received == b"code received\n"


def test_large_acp_frame_reaches_the_worker(tmp_path, monkeypatch):
    authority, provider = client(tmp_path, monkeypatch, ("ok", '{"type":"final","answer":"long prompt read"}'))
    messages = [{"role": "user", "content": "x" * 135_000 + "-last-bytes"}]
    with acp_turn_scope():
        response = provider.create(model=MODEL, messages=messages)
    assert response.choices[0].message.content == "long prompt read"
    child, = authority.processes
    assert child.stdin.closed and child.stdout.closed and child.stderr.closed


def test_production_not_discovered_and_exits_before_other_routes(tmp_path, monkeypatch):
    from agent.agent_runtime_helpers import create_openai_client
    from agent.auxiliary_client import resolve_provider_client
    from hermes_cli import runtime_provider as router
    from providers import get_provider_profile, list_providers
    from tui_gateway.server import _resolve_runtime_with_fallback

    def forbidden(*_, **__):
        pytest.fail("the reserved route entered the HTTP/fallback ladder")

    monkeypatch.setattr(router, "_ladder_rungs", forbidden)
    assert get_provider_profile(PROVIDER) is None
    assert PROVIDER not in {p.name for p in list_providers()}
    cfg = {"fallback_providers": [{"provider": "custom", "model": "fixture"}]}
    for operation in (lambda: router.resolve_runtime_with_fallback(cfg, requested=PROVIDER, explicit_base_url="https://fixture.invalid", explicit_api_key="fixture"),
                      lambda: _resolve_runtime_with_fallback({"requested": PROVIDER}),
                      lambda: create_openai_client(SimpleNamespace(provider=PROVIDER), {}, reason="fixture", shared=False)):
        with pytest.raises(AgyError) as failure:
            operation()
        assert failure.value.code == "unavailable"
    assert resolve_provider_client(PROVIDER, explicit_base_url="https://fixture.invalid") == (None, None)


def test_fixed_launch_environment_is_not_inherited(tmp_path, monkeypatch):
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "ambient-fixture")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "ambient-fixture")
    child = agy_runtime.child_environment(tmp_path)
    assert set(child) == {"HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "TMPDIR", "LANG"}
    assert all(str(tmp_path) in value for key, value in child.items() if key != "LANG")
    pointer = tmp_path / "alias"
    pointer.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(AgyError, match="unavailable"):
        agy_runtime.child_environment(pointer)



def test_generation_withdrawn_after_child_finishes_before_response(tmp_path, monkeypatch):
    from providers.agy_policy import AgyError
    from hermes_runtime.standalone import agy_runtime

    authority = Authority(tmp_path, [("ok", '{"type":"final","answer":"not published"}')])
    monkeypatch.setattr(agy_runtime, "admit", lambda *_: authority)
    real_receive = AGY.AcpTurn.receive

    def finish_then_withdraw(turn, *args, **kwargs):
        outcome = real_receive(turn, *args, **kwargs)
        monkeypatch.setattr(authority, "active", lambda _home: None)
        return outcome

    monkeypatch.setattr(AGY.AcpTurn, "receive", finish_then_withdraw)
    client = agy_runtime.profile_for(tmp_path).create_client(cancelled=lambda: False)
    with acp_turn_scope(), pytest.raises(AgyError) as error:
        client.create(model=MODEL, messages=[{"role": "user", "content": "Inert"}])
    assert error.value.code == "auth_required"
    assert len(authority.processes) == 1 and authority.processes[0].returncode is not None
