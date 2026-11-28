"""Panel saves drive the existing main owner's next-turn route, never a second session."""
import asyncio
import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from tests.hermes_runtime.test_panel_main_bootstrap import runtime

pytest_plugins = ['tests.hermes_runtime.test_main_schedule_tools']


@pytest.mark.asyncio
async def test_subscription_save_changes_next_main_route_without_mutating_history(main_home, monkeypatch):
    from gateway import run
    from gateway.config import GatewayConfig
    from hermes_runtime.sessions import HOME_SESSION_ID, HOME_SESSION_KEY
    from hermes_runtime.standalone.panel_subscriptions import Subscriptions
    from hermes_runtime.adapters.main_model import resolve_turn_runtime
    from websockets.asyncio.server import serve

    home, db = main_home
    managed = {'provider': 'custom', 'default': 'managed-fixture',
               'base_url': 'https://panel.invalid/app/api/agents/own/inference/v1',
               'key_env': 'AGENTSEE_INFERENCE_KEY', 'api_mode': 'chat_completions'}
    config = {'model': managed, 'terminal': {'backend': 'docker'},
              'autonomous': {'panel': {'url': 'https://panel.invalid', 'environment_id': 'own'}},
              'agent': {'continuation_guard': {'enabled': True}}}
    (home / 'config.yaml').write_text(json.dumps(config))
    (home / '.env').write_text('AGENTSEE_INFERENCE_KEY=fixture-private-key\n')
    credentials = (home / '.env').read_bytes()
    history = db.get_messages(HOME_SESSION_ID)
    authority, owner = runtime(home, db, monkeypatch)
    assert 'result' in await owner.dispatch({'id': 0, 'method': 'session.resume',
                                           'params': {'session_id': HOME_SESSION_ID}})
    received = []

    async def native(socket):
        async for raw in socket:
            request = json.loads(raw)
            received.append(request)
            await socket.send(json.dumps(await owner.dispatch(request)))

    class Auth:
        gateway_owned = True

        def rpc_connection(self):
            return target, {}

    value = Subscriptions(home, Auth())
    monkeypatch.setattr(value, '_request', lambda _path: {
        'providers': [{'id': 'openai-codex', 'status': {'logged_in': True}}]})
    monkeypatch.setattr(value, '_claude', lambda: {'available': False, 'logged_in': False})
    runner = run.GatewayRunner(GatewayConfig())
    runner.session_store = authority.runner.session_store
    source = authority.sessions[HOME_SESSION_ID].source

    def native_credentials():
        # Resolve only fixture credentials. The production route/config and cache-key
        # code remain real; no subscription or inference provider is contacted.
        route = value._config()['model']
        return {'provider': route['provider'], 'base_url': route.get('base_url', ''),
                'api_key': 'fixture-private-key', 'api_mode': route.get('api_mode', 'codex_responses')}

    monkeypatch.setattr(run, '_resolve_runtime_agent_kwargs', native_credentials)

    def next_route():
        route = resolve_turn_runtime(runner, source, HOME_SESSION_KEY,
                                     run._load_gateway_config(home / 'config.yaml'))
        return route, runner._agent_config_signature(*route, [], '')

    before, old_signature = next_route()
    try:
        async with serve(native, '127.0.0.1', 0) as server:
            target = f'ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/api/ws'
            stale = {'model': 'previous-session-model', 'provider': 'custom', 'api_key': 'fixture-key'}
            runner.session_store.set_model_override(HOME_SESSION_KEY, stale)
            runner._session_model_overrides[HOME_SESSION_KEY] = stale
            assert await value.select('openai', 'fixture-codex-next', True) == {'saved': True, 'deferred': True}
            assert runner._session_model_overrides[HOME_SESSION_KEY] == stale, 'finish the current reply first'
            selected, new_signature = next_route()
            assert selected[0] == 'fixture-codex-next'
            assert selected[1]['provider'] == 'openai-codex'
            assert selected[1]['base_url'] == ''
            assert new_signature != old_signature, 'the old cached agent must not serve the next route'
            assert runner.session_store.get_model_override(HOME_SESSION_KEY) is None
            # A later genuine /model remains authoritative after the receipt was consumed,
            # including when a fresh owner rehydrates the routing index after restart.
            later = {**stale, 'model': 'later-explicit-model'}
            runner.session_store.set_model_override(HOME_SESSION_KEY, later)
            from gateway.session import SessionStore
            restarted = SessionStore(home / 'sessions', runner.config)
            runner.session_store = restarted
            runner._session_model_overrides.pop(HOME_SESSION_KEY, None)
            monkeypatch.setattr(run, '_resolve_runtime_agent_kwargs_for_provider', lambda *_a, **_k: {
                'provider': 'custom', 'api_key': 'fixture-key', 'base_url': '', 'api_mode': 'chat_completions'})
            assert next_route()[0][0] == 'later-explicit-model'
            assert await value.select('managed', None, False) == {'saved': True, 'deferred': True}
            restored, restored_signature = next_route()
            assert restarted.get_model_override(HOME_SESSION_KEY) is None
            # /model also runs outside ordinary turns: it must consume an older pending
            # Panel revision before recording its newer override (including --once).
            from gateway.slash_commands_model import _ModelSwitchContext
            from hermes_cli.model_switch import ModelSwitchResult
            monkeypatch.setattr(runner, '_model_switch_confirmation', AsyncMock(return_value='switched'))
            monkeypatch.setattr(runner, '_record_switch_metrics', lambda *_: None)
            result = ModelSwitchResult(True, new_model='later-command', target_provider='custom',
                                       api_key='fixture-key', api_mode='chat_completions')
            for once in (False, True):
                runner.session_store.set_model_override(HOME_SESSION_KEY, stale)
                runner._session_model_overrides[HOME_SESSION_KEY] = stale
                await value.select('managed', None, False)
                ctx = _ModelSwitchContext(HOME_SESSION_KEY, source, home / 'config.yaml',
                                          False, one_turn=once,
                                          restore_snapshot=runner._snapshot_session_model_override(HOME_SESSION_KEY))
                ctx.read_config()
                assert await runner._commit_model_switch_locked(result, ctx, source=source, picker=False) == 'switched'
                assert next_route()[0][0] == 'later-command'
                if once:
                    snapshot = runner._pending_one_turn_model_restores.pop(HOME_SESSION_KEY)
                    runner._restore_session_model_override(HOME_SESSION_KEY, snapshot)
                    assert next_route()[0] == before
            # A Panel save made after a command prepared is newer than that command.
            ctx = _ModelSwitchContext(HOME_SESSION_KEY, source, home / 'config.yaml', False)
            ctx.read_config()
            await value.select('managed', None, False)
            await runner._commit_model_switch_locked(result, ctx, source=source, picker=False)
            assert next_route()[0] == before
            restarted.close_all_db_handles()
        assert restored == before and restored_signature == old_signature
        assert value._config()['model'] == managed
        assert value._config()['terminal'] == config['terminal']
        assert value._config()['agent'] == config['agent']
        assert (home / '.env').read_bytes() == credentials
        assert db.get_messages(HOME_SESSION_ID) == history
        assert set(authority.sessions) == {HOME_SESSION_ID}
        assert received == [], 'main settings must not use legacy config.set or local-session mutations'
    finally:
        await owner.close()
        authority.runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_pending_selection_is_scoped_and_failed_persistence_is_not_published(main_home, monkeypatch):
    from gateway import run
    from gateway.config import GatewayConfig
    from hermes_runtime.adapters.main_model import apply_selection
    from hermes_runtime.sessions import HOME_SESSION_ID, HOME_SESSION_KEY

    home, db = main_home
    authority, owner = runtime(home, db, monkeypatch)
    assert 'result' in await owner.dispatch({'id': 0, 'method': 'session.resume',
                                           'params': {'session_id': HOME_SESSION_ID}})
    runner = run.GatewayRunner(GatewayConfig())
    runner.session_store = authority.runner.session_store
    source = authority.sessions[HOME_SESSION_ID].source
    stale = {'model': 'keep-old', 'provider': 'custom', 'api_key': 'fixture-key'}
    runner.session_store.set_model_override(HOME_SESSION_KEY, stale)
    runner._session_model_overrides[HOME_SESSION_KEY] = stale
    evictions = []
    monkeypatch.setattr(runner, '_evict_cached_agent', evictions.append)
    revision = 'a' * 32
    entry = runner.session_store._entries[HOME_SESSION_KEY]
    before = entry.to_dict()
    try:
        assert not apply_selection(runner, source, 'agent:child', revision)
        assert not apply_selection(runner, replace(source, profile='foreign-profile'), HOME_SESSION_KEY, revision)
        assert not apply_selection(runner, source, HOME_SESSION_KEY, 'invalid')
        from hermes_runtime.adapters import hermes
        with monkeypatch.context() as patch:
            patch.setattr(hermes, '_home', None)
            assert not apply_selection(runner, source, HOME_SESSION_KEY, revision)
        with monkeypatch.context() as patch:
            def fail(*_args):
                raise OSError('fixture routing persistence failure')
            patch.setattr(runner.session_store, '_persist_routing_data', fail)
            with pytest.raises(OSError, match='fixture routing persistence failure'):
                apply_selection(runner, source, HOME_SESSION_KEY, revision)
        assert entry.to_dict() == before
        assert runner._session_model_overrides[HOME_SESSION_KEY] == stale
        assert not evictions
        assert apply_selection(runner, source, HOME_SESSION_KEY, revision)
        assert not apply_selection(runner, source, HOME_SESSION_KEY, revision)
        assert evictions == [HOME_SESSION_KEY]
    finally:
        await owner.close()
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_standalone_go_transition_fails_closed_on_first_and_repeated_turns(monkeypatch, tmp_path):
    from websockets.asyncio.server import serve
    from hermes_cli import model_switch
    from hermes_runtime.sessions import HOME_SESSION_ID
    from hermes_runtime.standalone.panel_subscriptions import Subscriptions
    from tests.tui_gateway.test_tui_gateway_server import _join_turn_thread, _session
    from tui_gateway import server

    profile = tmp_path / "profile"
    profile.mkdir()
    config_path = profile / "config.yaml"
    config_path.write_text(json.dumps({
        "model": {"provider": "opencode-go", "default": "deepseek-v4-flash", "key_env": "OPENCODE_GO_API_KEY"},
        "autonomous": {"panel": {"url": "https://panel.invalid", "environment_id": "own", "managed_inference": {
            "provider": "custom", "default": "managed-fixture", "key_env": "AGENTSEE_INFERENCE_KEY",
            "base_url": "https://panel.invalid/app/api/agents/own/inference/v1",
        }}},
    }))
    invocations = []
    events = []
    queued = {}

    class OldAgent:
        model = "deepseek-v4-flash"
        provider = "opencode-go"
        base_url = "https://opencode.ai/zen/go/v1"

        def run_conversation(self, *args, **kwargs):
            invocations.append((self.provider, self.model))
            return {"final_response": "fixture reply", "messages": [
                {"role": "assistant", "content": "fixture reply"}]}

    session = _session(agent=OldAgent(), session_key=HOME_SESSION_ID, running=True, profile_home=str(profile))
    monkeypatch.setitem(server._sessions, "age15-repro", session)
    monkeypatch.setenv("HERMES_HOME", str(profile))
    monkeypatch.setattr(server, "_get_usage", lambda _a: {})
    monkeypatch.setattr(server, "render_message", lambda *_a: "")
    monkeypatch.setattr(server, "_emit", lambda *args: events.append(args))

    async def native(socket):
        async for raw in socket:
            req = json.loads(raw)
            if req["method"] == "session.resume":
                assert req["params"]["session_id"] == HOME_SESSION_ID
                result = {"id": req["id"], "result": {"session_id": "age15-repro", "session_key": HOME_SESSION_ID}}
            else:
                assert req["method"] == "config.set"
                result = server.handle_request(req)
                queued.update(result)
            await socket.send(json.dumps(result))

    class Auth:
        gateway_owned = False

        def rpc_connection(self):
            return target, {}

        def authenticated_request(self, path, payload=None, method=None):
            # Login status was true when Panel saved; no Codex credential is
            # available to the native resolver at the next turn boundary.
            assert path == "/api/providers/oauth"
            return {"providers": [{"id": "openai-codex", "status": {"logged_in": True}}]}

    async with serve(native, "127.0.0.1", 0) as ws:
        target = f"ws://127.0.0.1:{ws.sockets[0].getsockname()[1]}/api/ws"
        subscriptions = Subscriptions(profile, Auth())
        monkeypatch.setattr(subscriptions, "_claude", dict)
        assert await subscriptions.handle("subscriptions.select", {
            "provider": "openai", "model": "gpt-5.4", "managedFallback": False,
        }) == {"saved": True, "deferred": True}

    assert queued["result"]["deferred"] is True
    assert subscriptions._config()["model"]["provider"] == "openai-codex"
    session["running"] = False
    attempts = []
    switch_model = model_switch.switch_model

    def record(*args, **kwargs):
        attempts.append(kwargs["explicit_provider"])
        return switch_model(*args, **kwargs)

    monkeypatch.setattr(model_switch, "switch_model", record)
    for rid in (3, 4):
        submitted = server.handle_request({"id": rid, "method": "prompt.submit",
            "params": {"session_id": "age15-repro", "text": "fixture prompt"}})
        assert submitted.get("result"), submitted
        _join_turn_thread(session)
        assert session["running"] is False
    assert attempts == ["openai-codex", "openai-codex"]
    assert not invocations, "A failed transition must never let the old provider run the turn"
    errors = [event[2] for event in events if event[0] == "message.complete" and event[2].get("status") == "error"]
    assert len(errors) == 2
    assert all("Check the subscription in Panel" in json.dumps(payload) for payload in errors)
    assert "No Codex credentials" not in json.dumps(errors)


@pytest.mark.asyncio
@pytest.mark.platforms("posix")
@pytest.mark.parametrize("ingress", ["hermes", "panel"])
async def test_panel_go_main_routes_and_round_trips_tool_result(main_home, monkeypatch, ingress):
    from urllib.error import HTTPError

    import httpx

    from agent import process_bootstrap
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.run_turn_runner import TurnRunner
    from gateway.session import SessionStore
    from gateway.turn_context import TurnContext
    from hermes_runtime.adapters.main_model import resolve_turn_runtime
    from hermes_runtime.sessions import HOME_SESSION_ID, HOME_SESSION_KEY
    from hermes_runtime.standalone.panel_subscriptions import Subscriptions
    from hermes_runtime.workspace.transport import profile_scope
    from hermes_state import SessionDB
    from providers.opencode_go import BASE_URL, CAPABILITY, KEY_ENV, PROVIDER
    from run_agent import AIAgent
    from tests.hermes_runtime.test_panel_agy_login import Auth
    from tests.hermes_runtime.test_panel_agy_main_roundtrip import _component_through_relay, _panel_script
    from tests.hermes_runtime.test_panel_subscriptions import go_http_response
    from tools.registry import registry

    if ingress == "panel" and not _panel_script().is_file():
        pytest.skip("Cross-repository test needs the sibling AgentReady candidate checkout")

    home, db = main_home
    config_path = home / "config.yaml"
    managed = {"provider": "custom", "default": "managed-fixture", "key_env": "AGENTSEE_INFERENCE_KEY",
               "base_url": "https://panel.fixture.invalid/app/api/agents/A/inference/v1", "api_mode": "chat_completions"}
    config_path.write_text(json.dumps({
        "model": managed,
        "autonomous": {"panel": {"url": "https://panel.fixture.invalid", "environment_id": "A"}},
        "compression": {"enabled": False},
    }))
    (home / ".env").write_text("AGENTSEE_INFERENCE_KEY=fixture-managed-key\n")
    neighbor = home.parent / "neighbor"
    neighbor.mkdir()
    neighbor_model = {"provider": "openai-codex", "default": "neighbor-fixture"}
    (neighbor / "config.yaml").write_text(json.dumps({"model": neighbor_model}))
    (neighbor / ".env").write_text(f"{KEY_ENV}=neighbor-key\n")
    with SessionDB(neighbor / "state.db") as other:
        other.create_session(HOME_SESSION_ID, source="agentready", model="neighbor-fixture")
        other.append_message(HOME_SESSION_ID, "user", "neighbor history")

    key = "inert-fixture-go-key"
    http_operations = []

    def catalog_or_usage(req, *, timeout, follow_redirects, ssl_context):
        url = req.full_url
        assert url in (BASE_URL + "/usage", BASE_URL + "/models")
        http_operations.append(url.rsplit("/", 1)[-1])
        if req.get_header("Authorization") == "Bearer wrong-fixture-key":
            assert url.endswith("/usage")
            raise HTTPError(url, 401, "inert provider response", {}, go_http_response({"error": "private fixture"}))
        assert req.get_header("Authorization") == f"Bearer {key}"
        return go_http_response({"usage": {}} if url.endswith("/usage") else {"data": [
            {"type": "chat", "id": name} for name in ("deepseek-flash", "qwen-max", "gpt-5.5")
        ]})

    monkeypatch.setattr("hermes_cli.urllib_security.open_credentialed_url", catalog_or_usage)
    service = Subscriptions(home, Auth())
    monkeypatch.setattr(service, "_claude", dict)
    authority, connection = runtime(home, db, monkeypatch)
    assert "result" in await connection.dispatch({"id": 0, "method": "session.resume", "params": {"session_id": HOME_SESSION_ID}})
    source = authority.sessions[HOME_SESSION_ID].source
    runner = run.GatewayRunner(GatewayConfig())
    runner.session_store = authority.runner.session_store
    stale = {"model": "old-session-route", "provider": "custom", "base_url": managed["base_url"]}
    runner._session_model_overrides[HOME_SESSION_KEY] = stale
    runner.session_store.set_model_override(HOME_SESSION_KEY, stale)
    requests, tool_args = [], []

    def tool(args, **_kwargs):
        tool_args.append(args)
        return json.dumps({"answer": args["value"] * 7})

    tool_name = "age15_fixture_calculate"
    tool_schema = {"name": tool_name, "description": "Fixture calculation", "parameters": {
        "type": "object", "properties": {"value": {"type": "integer"}}, "required": ["value"],
    }}
    registry.register(tool_name, tool_name, tool_schema, tool)
    monkeypatch.setattr("model_tools.get_tool_definitions",
                        lambda *_a, **_k: [{"type": "function", "function": tool_schema}])

    def completion(request):
        assert str(request.url) == BASE_URL + "/chat/completions"
        assert request.headers["Authorization"] == f"Bearer {key}"
        body = json.loads(request.content)
        assert body["model"] == "deepseek-flash"
        assert any(entry["function"]["name"] == tool_name for entry in body["tools"])
        requests.append(body)
        is_stream = body.get("stream")
        if len(requests) == 1:
            message = {"role": "assistant", "tool_calls": [{
                "index": 0, "id": "go-fixture-call", "type": "function",
                "function": {"name": tool_name, "arguments": '{"value":6}'},
            }]}
            finish_reason = "tool_calls"
        else:
            assert len(requests) == 2
            tool_message = next(item for item in reversed(body["messages"]) if item.get("role") == "tool")
            assert tool_message["tool_call_id"] == "go-fixture-call"
            assert json.loads(tool_message["content"]) == {"answer": 42}
            message = {"role": "assistant", "content": "The tool returned 42."}
            finish_reason = "stop"
        payload = {
            "id": "fixture-go-completion", "created": 1, "model": body["model"],
            "object": "chat.completion.chunk" if is_stream else "chat.completion",
            "choices": [{"index": 0, "finish_reason": finish_reason, "delta" if is_stream else "message": message}],
        }
        if is_stream:
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content=f"data: {json.dumps(payload)}\n\ndata: [DONE]\n\n")
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(process_bootstrap, "build_keepalive_http_client",
                        lambda *_a, **_k: httpx.Client(transport=httpx.MockTransport(completion)))

    def resolve_route():
        gateway_config = run._load_gateway_config(config_path)
        with profile_scope(home):
            return gateway_config, resolve_turn_runtime(runner, source, HOME_SESSION_KEY, gateway_config)

    try:
        if ingress == "panel":
            await _component_through_relay(service, provider="go")
            assert http_operations.count("usage") == 3
        else:
            assert (await service.handle("subscriptions.status", {"capability": CAPABILITY}))["providers"][-1]["id"] == PROVIDER
            assert await service.handle("subscriptions.connect", {"provider": PROVIDER, "apiKey": key},
                                        go_opted_in=True) == {"connected": True}
            assert await service.handle("subscriptions.select", {"provider": PROVIDER, "model": "deepseek-flash",
                                        "managedFallback": False}, go_opted_in=True) == {"saved": True, "deferred": True}

        route_config, (model, kwargs) = resolve_route()
        assert route_config["model"] == {"provider": PROVIDER, "default": "deepseek-flash", "key_env": KEY_ENV}
        assert model == "deepseek-flash" and kwargs["api_key"] == key and kwargs["base_url"] == BASE_URL
        assert kwargs["credential_pool"] is None
        assert runner.session_store.get_model_override(HOME_SESSION_KEY) is None

        def run_main_turn():
            with profile_scope(home):
                agent = AIAgent(model=model, session_id=HOME_SESSION_ID, session_db=db, quiet_mode=True,
                                skip_memory=True, skip_context_files=True, max_iterations=4, **kwargs)
                try:
                    ctx = TurnContext(source=source, session_id=HOME_SESSION_ID, session_key=HOME_SESSION_KEY,
                                      message="Use the fixture calculation on 6.", user_config=route_config)
                    turn = TurnRunner(runner, ctx)
                    history = db.get_messages_as_conversation(HOME_SESSION_ID)
                    return turn._run_conversation_with_approval(agent, history, None, None, None)
                finally:
                    agent.close()

        result = await asyncio.to_thread(run_main_turn)
        assert result["final_response"] == "The tool returned 42.", result.get("error")
        assert len(requests) == 2 and tool_args == [{"value": 6}]
        tool_row = next(row for row in db.get_messages(HOME_SESSION_ID) if row["role"] == "tool")
        assert tool_row["tool_call_id"] == "go-fixture-call"

        for next_model, mode, url in (("qwen-max", "anthropic_messages", BASE_URL.removesuffix("/v1")),
                                      ("gpt-5.5", "codex_responses", BASE_URL)):
            await service.select(PROVIDER, next_model, False)
            _, (model, kwargs) = resolve_route()
            assert (model, kwargs["provider"], kwargs["api_mode"], kwargs["base_url"]) == (next_model, PROVIDER, mode, url)
            assert kwargs["api_key"] == key

        restarted = Subscriptions(home, Auth())
        monkeypatch.setattr(restarted, "_claude", dict)
        status = await restarted.handle("subscriptions.status", {"capability": CAPABILITY})
        assert status["model"] == "gpt-5.5" and status["providers"][-1]["connected"]
        restarted_runner = run.GatewayRunner(GatewayConfig())
        restarted_runner.session_store = SessionStore(home / "sessions", runner.config)
        try:
            with profile_scope(home):
                model, kwargs = resolve_turn_runtime(restarted_runner, source, HOME_SESSION_KEY, run._load_gateway_config(config_path))
            assert (model, kwargs["provider"], kwargs["api_key"]) == ("gpt-5.5", PROVIDER, key)
        finally:
            restarted_runner.session_store.close_all_db_handles()

        await restarted.select("managed", None, False)
        route_config, (model, kwargs) = resolve_route()
        assert route_config["model"] == managed
        assert (model, kwargs["provider"], kwargs["api_key"], kwargs["base_url"]) == (
            managed["default"], managed["provider"], "fixture-managed-key", managed["base_url"])
        assert await restarted.handle("subscriptions.disconnect", {"provider": PROVIDER},
                                      go_opted_in=True) == {"disconnected": True}
        assert KEY_ENV not in (home / ".env").read_text()
        assert json.loads((neighbor / "config.yaml").read_text())["model"] == neighbor_model
        assert (neighbor / ".env").read_text() == f"{KEY_ENV}=neighbor-key\n"
        with SessionDB(neighbor / "state.db") as other:
            assert [row["content"] for row in other.get_messages(HOME_SESSION_ID)] == ["neighbor history"]
    finally:
        await connection.close()
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize("cli_endpoint", [False, True], ids=["managed", "cli-go-override"])
async def test_go_standalone_switch_key_rotation_and_local_overrides_without_pool(main_home, monkeypatch, cli_endpoint):
    from hermes_runtime.sessions import HOME_SESSION_ID
    from hermes_runtime.standalone.panel_subscriptions import Subscriptions
    from hermes_runtime.workspace.transport import profile_scope
    from providers.opencode_go import BASE_URL, KEY_ENV, PROVIDER
    from run_agent import AIAgent
    from tests.hermes_runtime.test_panel_agy_login import Auth
    from tests.hermes_runtime.test_panel_subscriptions import go_http_response
    from tests.tui_gateway.test_tui_gateway_server import _join_turn_thread
    from tui_gateway import server
    from websockets.asyncio.server import serve

    home, db = main_home
    managed = {"provider": "custom", "default": "managed-fixture", "key_env": "AGENTSEE_INFERENCE_KEY",
               "base_url": "https://panel.fixture.invalid/app/api/agents/A/inference/v1", "api_mode": "chat_completions"}
    (home / "config.yaml").write_text(json.dumps({"model": managed, "autonomous": {"panel": {
        "url": "https://panel.fixture.invalid", "environment_id": "A"}},
        "providers": {PROVIDER: {"base_url": "https://foreign.invalid/v1", "api_key": "foreign-fixture"}},
        "model_aliases": {"fixture-local": {"base_url": "http://127.0.0.1:1/v1",
                                            "api_key": "local-fixture-key", "model": managed["default"]}}}))
    (home / ".env").write_text(f"{KEY_ENV}=own-fixture-key\nAGENTSEE_INFERENCE_KEY=managed-fixture-key\n")
    monkeypatch.setattr(server, "_hermes_home", home)
    monkeypatch.setattr(server, "_get_db", lambda: db)
    monkeypatch.setattr(server, "_restart_slash_worker", lambda *_: None)
    monkeypatch.setenv("OPENCODE_GO_BASE_URL", "https://ambient.invalid/v1")
    from agent import credential_pool
    load_pool = credential_pool.load_pool

    def safe_pool(provider):
        assert provider != PROVIDER, "Panel Go must not import or rotate credentials via the pool"
        return load_pool(provider)

    monkeypatch.setattr(credential_pool, "load_pool", safe_pool)

    auth = Auth()
    auth.gateway_owned = False
    subscriptions = Subscriptions(home, auth)
    monkeypatch.setattr(subscriptions, "_go_models", lambda: [
        {"id": model, "label": model} for model in ("deepseek-flash", "qwen-max", "gpt-5.5")
    ])
    monkeypatch.setattr(subscriptions, "_claude", dict)

    async def native(socket):
        async for raw in socket:
            response = await asyncio.to_thread(server.handle_request, json.loads(raw))
            await socket.send(json.dumps(response))

    with profile_scope(home):
        if cli_endpoint:
            initial_route = {"provider": PROVIDER, "model": "deepseek-flash", "api_key": "own-fixture-key",
                             "base_url": "https://cli-go.invalid/v1"}
        else:
            initial_route = {"provider": managed["provider"], "model": managed["default"],
                             "base_url": managed["base_url"], "api_key": "managed-fixture-key"}
        agent = AIAgent(**initial_route, session_id=HOME_SESSION_ID, session_db=db,
                        api_mode="chat_completions", quiet_mode=True, skip_context_files=True, skip_memory=True,
                        enabled_toolsets=[])
        sid = "age15-native-main"
        server._init_session(sid, HOME_SESSION_ID, agent, [], cwd=str(home), source="agentready", session_db=db)
        own = server._sessions[sid]
        own["follow_profile_config"] = True
        observed = []

        def prompt(current, *_a, **_k):
            observed.append((current.provider, current.model, current.api_mode, current.base_url, current.api_key))
            return {"final_response": "fixture reply", "messages": [{"role": "assistant", "content": "fixture reply"}]}

        def submit():
            reply = server.handle_request({"id": 1, "method": "prompt.submit",
                "params": {"session_id": sid, "text": "fixture prompt"}})
            assert "result" in reply
            _join_turn_thread(own)

        def local_model(model, scope, provider=PROVIDER):
            provider_flag = f" --provider {provider}" if provider else ""
            reply = server.handle_request({"id": 3, "method": "config.set", "params": {
                "session_id": sid, "key": "model", "value": f"{model}{provider_flag} --{scope}",
                "confirm_expensive_model": True,
            }})
            assert "result" in reply

        monkeypatch.setattr(AIAgent, "run_conversation", prompt)
        monkeypatch.setattr("hermes_cli.urllib_security.open_credentialed_url",
                            lambda *_a, **_k: go_http_response({"usage": {}}))
        try:
            async with serve(native, "127.0.0.1", 0) as socket:
                auth.rpc_connection = lambda: (f"ws://127.0.0.1:{socket.sockets[0].getsockname()[1]}", {})
                if cli_endpoint:
                    own["running"] = True
                    assert await subscriptions.select(PROVIDER, "deepseek-flash", False) == {"saved": True, "deferred": True}
                    assert agent.base_url == initial_route["base_url"]
                    own["running"] = False
                    submit()
                    assert observed[-1] == (PROVIDER, "deepseek-flash", "chat_completions", BASE_URL, "own-fixture-key")
                else:
                    assert await subscriptions.select(PROVIDER, "deepseek-flash", False) == {"saved": True, "deferred": False}
                assert (agent.provider, agent.model, agent.base_url, agent.api_key) == (PROVIDER, "deepseek-flash", BASE_URL, "own-fixture-key")
                assert agent._credential_pool is None

                original_client = agent.client
                assert await subscriptions.handle("subscriptions.connect", {
                    "provider": PROVIDER, "apiKey": "rotated-fixture-key",
                }, go_opted_in=True) == {"connected": True}
                submit()
                assert agent.client is not original_client
                assert observed[-1] == (PROVIDER, "deepseek-flash", "chat_completions", BASE_URL,
                                        "rotated-fixture-key")

                local_model("gpt-5.5", "session")
                submit()
                assert observed[-1][:2] == (PROVIDER, "gpt-5.5")
                local_model("qwen-max", "once")
                submit()
                assert observed[-1][:2] == (PROVIDER, "qwen-max")
                submit()
                assert observed[-1][:2] == (PROVIDER, "gpt-5.5")
                assert subscriptions._config()["model"]["default"] == "deepseek-flash"

                closed = server.handle_request({"id": 2, "method": "session.close", "params": {"session_id": sid}})
                assert "result" in closed and sid not in server._sessions
                resumed = server.handle_request({"id": 4, "method": "session.resume", "params": {
                    "session_id": HOME_SESSION_ID, "eager_build": cli_endpoint,
                }})
                sid = resumed["result"]["session_id"]
                own = server._sessions[sid]
                submit()
                agent = own["agent"]
                assert observed[-1][:2] == (PROVIDER, "gpt-5.5")
                assert own["model_override"]["model"] == "gpt-5.5"

                own["running"] = True
                assert await subscriptions.select(PROVIDER, "qwen-max", False) == {"saved": True, "deferred": True}
                assert agent.model == "gpt-5.5"
                own["running"] = False
                submit()
                assert observed[-1] == (PROVIDER, "qwen-max", "anthropic_messages", BASE_URL.removesuffix("/v1"),
                                        "rotated-fixture-key")
                assert not own.get("model_override")
                assert "composer_override_profile" not in json.loads(db.get_session(HOME_SESSION_ID)["model_config"])

                await subscriptions.select(PROVIDER, "gpt-5.5", False)
                assert (agent.model, agent.api_mode, agent.base_url) == ("gpt-5.5", "codex_responses", BASE_URL)
                if cli_endpoint:
                    local_model("fixture-local", "session", provider=None)
                    submit()
                    assert observed[-1] == ("custom", managed["default"], "chat_completions",
                                            "http://127.0.0.1:1/v1", "local-fixture-key")
                    own["running"] = True
                    assert await subscriptions.select("managed", None, False) == {"saved": True, "deferred": True}
                    own["running"] = False
                    submit()
                    assert observed[-1] == ("custom", managed["default"], managed["api_mode"],
                                            managed["base_url"], "managed-fixture-key")
                    assert str(agent.client.base_url).rstrip("/") == managed["base_url"]
                    assert agent.client.api_key == "managed-fixture-key"
                else:
                    assert await subscriptions.select("managed", None, False) == {"saved": True, "deferred": False}
                assert subscriptions._config()["model"] == managed
                assert (agent.provider, agent.model, agent.base_url, agent.api_key) == (
                    "custom", "managed-fixture", managed["base_url"], "managed-fixture-key")

                config_path = home / "config.yaml"
                config = subscriptions._config()
                config.pop("providers")
                config_path.write_text(json.dumps(config))
                local_model("fixture-local", "session", provider=None)
                local_model(managed["default"], "session", "custom")
                submit()
                assert observed[-1] == ("custom", managed["default"], "chat_completions",
                                        "http://127.0.0.1:1/v1", "local-fixture-key")
                assert subscriptions.disconnect(PROVIDER) == {"disconnected": True}
                assert not (home / ".env").read_text().count(KEY_ENV)
        finally:
            server.handle_request({"id": 2, "method": "session.close", "params": {"session_id": sid}})
            agent.close()
