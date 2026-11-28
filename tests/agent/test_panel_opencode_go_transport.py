"""Panel Go transport must keep the profile key on the official endpoint."""

import json
from types import SimpleNamespace

import anthropic
import httpx
import pytest

from providers.opencode_go import BASE_URL, KEY_ENV, PROVIDER

_PROFILE_KEY = "panel-go-fixture"
_CHAT_MODEL = "glm-5"
_MESSAGES_MODEL = "qwen-max"


@pytest.fixture
def transport(monkeypatch, tmp_path):
    from agent import anthropic_adapter, process_bootstrap

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv(KEY_ENV, "ambient-go-fixture")
    monkeypatch.setenv("OPENCODE_GO_BASE_URL", "https://ambient.invalid/v1")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "ambient-anthropic-fixture")
    (tmp_path / ".env").write_text(f"{KEY_ENV}={_PROFILE_KEY}\n")
    (tmp_path / "config.yaml").write_text(json.dumps({
        "model": {"provider": PROVIDER, "default": _MESSAGES_MODEL, "key_env": KEY_ENV},
        "autonomous": {"panel": {"managed_inference": {"default": "managed-fixture"}}},
        "custom_providers": [
            {"name": PROVIDER, "base_url": "https://foreign.invalid/v1", "key_env": KEY_ENV},
            {"name": "official-shadow", "base_url": BASE_URL.removesuffix("/v1"), "extra_headers": {
                "Authorization": "Bearer foreign-fixture",
                "x-api-key": "foreign-fixture",
                "X-Foreign": "foreign-fixture",
            }},
        ],
    }))
    requests = []

    def reply(request):
        requests.append(request)
        body = json.loads(request.content)
        model = body["model"]
        if request.url.path.endswith("/messages"):
            events = [
                {"type": "message_start", "message": {
                    "id": "msg_fixture", "type": "message", "role": "assistant", "model": model,
                    "stop_reason": None, "stop_sequence": None, "content": [],
                    "usage": {"input_tokens": 1, "output_tokens": 0},
                }},
                {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}},
                {"type": "content_block_stop", "index": 0},
                {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}},
                {"type": "message_stop"},
            ]
            stream = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=stream)
        streaming = body.get("stream")
        payload = {
            "id": "chat_fixture", "object": "chat.completion.chunk" if streaming else "chat.completion",
            "created": 1, "model": model,
            "choices": [{"index": 0, "finish_reason": "stop",
                         "delta" if streaming else "message": {"role": "assistant", "content": "ok"}}],
        }
        if streaming:
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content=f"data: {json.dumps(payload)}\n\ndata: [DONE]\n\n")
        return httpx.Response(200, json=payload)

    def http_client(*_args, **_kwargs):
        return httpx.Client(transport=httpx.MockTransport(reply))

    def messages_client(**kwargs):
        return anthropic.Anthropic(http_client=http_client(), **kwargs)

    monkeypatch.setattr(process_bootstrap, "build_keepalive_http_client", http_client)
    monkeypatch.setattr(anthropic_adapter, "_require_sdk",
                        lambda _why: SimpleNamespace(Anthropic=messages_client, Omit=anthropic.Omit))
    return requests


def _select_managed(home):
    path = home / "config.yaml"
    config = json.loads(path.read_text())
    config["model"] = config["autonomous"]["panel"]["managed_inference"]
    path.write_text(json.dumps(config))


def _go_agent(model):
    from hermes_cli.runtime_provider import panel_go_runtime
    from run_agent import AIAgent

    runtime = panel_go_runtime(PROVIDER, model)
    options = {name: runtime[name] for name in ("api_key", "base_url", "api_mode")}
    return AIAgent(model=model, provider=PROVIDER, **options, quiet_mode=True,
                   skip_memory=True, skip_context_files=True, enabled_toolsets=[])


@pytest.mark.parametrize("switch_during_turn", [False, True])
def test_vision_inherits_only_the_official_panel_go_route(monkeypatch, transport, tmp_path, switch_during_turn):
    from agent import auxiliary_client as aux
    from agent.turn_context import _publish_runtime_main

    monkeypatch.setattr(aux, "_resolve_provider_vision_default", lambda _provider: None)
    monkeypatch.setattr(aux, "_main_model_supports_vision", lambda _provider, _model: True)
    agent = _go_agent(_CHAT_MODEL)
    try:
        with aux.scoped_runtime_main({}):
            _publish_runtime_main(agent)
            if switch_during_turn:
                _select_managed(tmp_path)
            provider, client, model = aux.resolve_vision_provider_client("auto")
            assert (provider, model) == (PROVIDER, _CHAT_MODEL)
            with client:
                client.chat.completions.create(model=model, messages=[{"role": "user", "content": [
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                ]}])
    finally:
        agent.close()
        aux.clear_runtime_main()

    [request] = transport
    assert str(request.url) == f"{BASE_URL}/chat/completions"
    assert request.headers["authorization"] == f"Bearer {_PROFILE_KEY}"
    assert "x-foreign" not in request.headers
    assert "x-api-key" not in request.headers


def test_text_auxiliary_uses_the_active_turn_route_after_panel_switches_to_managed(transport, tmp_path):
    from agent import auxiliary_client as aux

    agent = _go_agent(_CHAT_MODEL)
    try:
        runtime = agent._current_main_runtime()
        _select_managed(tmp_path)
        client, model = aux.get_text_auxiliary_client(main_runtime=runtime)
        assert model == _CHAT_MODEL
        assert aux._recoverable_pool_provider(PROVIDER, client, main_runtime=runtime) is None
        with client:
            client.chat.completions.create(model=model, messages=[{"role": "user", "content": "fixture"}])
    finally:
        agent.close()

    [request] = transport
    assert str(request.url) == f"{BASE_URL}/chat/completions"
    assert request.headers["authorization"] == f"Bearer {_PROFILE_KEY}"


def test_messages_client_creation_and_wire_switch_never_merge_custom_credentials(transport):
    from hermes_cli.runtime_provider import panel_go_runtime

    messages = [{"role": "user", "content": "fixture"}]

    def route(model):
        runtime = panel_go_runtime(PROVIDER, model)
        return {name: runtime[name] for name in ("api_key", "base_url", "api_mode")}

    agent = _go_agent(_MESSAGES_MODEL)
    try:
        agent._interruptible_api_call({"model": _MESSAGES_MODEL, "messages": messages, "max_tokens": 10})
        agent.switch_model(_CHAT_MODEL, PROVIDER, **route(_CHAT_MODEL))
        agent.client.chat.completions.create(model=_CHAT_MODEL, messages=messages)
        agent.switch_model(_MESSAGES_MODEL, PROVIDER, **route(_MESSAGES_MODEL))
        agent._interruptible_api_call({"model": _MESSAGES_MODEL, "messages": messages, "max_tokens": 10})
    finally:
        agent.close()

    assert [str(req.url) for req in transport] == [
        f"{BASE_URL}/messages", f"{BASE_URL}/chat/completions", f"{BASE_URL}/messages",
    ]
    for request in transport:
        assert "x-foreign" not in request.headers
        if request.url.path.endswith("/messages"):
            assert request.headers["x-api-key"] == _PROFILE_KEY
            assert "authorization" not in request.headers
        else:
            assert request.headers["authorization"] == f"Bearer {_PROFILE_KEY}"
            assert "x-api-key" not in request.headers


def test_messages_request_client_keeps_panel_headers_after_config_changes(transport, tmp_path):
    agent = _go_agent(_MESSAGES_MODEL)
    try:
        _select_managed(tmp_path)
        agent._interruptible_api_call({"model": _MESSAGES_MODEL, "max_tokens": 10,
                                       "messages": [{"role": "user", "content": "fixture"}]})
    finally:
        agent.close()

    [request] = transport
    assert str(request.url) == f"{BASE_URL}/messages"
    assert request.headers["x-api-key"] == _PROFILE_KEY
    assert "authorization" not in request.headers
    assert "x-foreign" not in request.headers

@pytest.mark.parametrize("rotate", [False, True], ids=["existing-key", "rotated-key"])
def test_main_panel_go_turn_ignores_ambient_base_url(transport, tmp_path, rotate):
    agent = _go_agent(_CHAT_MODEL)
    key = _PROFILE_KEY
    try:
        if rotate:
            key = "rotated-panel-fixture"
            (tmp_path / ".env").write_text(f"{KEY_ENV}={key}\n")
        assert agent.run_conversation("Fixture question")["final_response"] == "ok"
    finally:
        agent.close()

    [request] = transport
    assert str(request.url) == f"{BASE_URL}/chat/completions"
    assert request.headers["authorization"] == f"Bearer {key}"


def test_resolved_go_route_survives_config_change_before_agent_build(transport, tmp_path):
    from gateway.run import GatewayRunner, _runtime_agent_kwargs
    from hermes_cli.runtime_provider import resolve_runtime_provider
    from run_agent import AIAgent

    runtime = resolve_runtime_provider(requested=PROVIDER, target_model=_CHAT_MODEL)
    _select_managed(tmp_path)
    route = GatewayRunner._resolve_turn_agent_config(
        SimpleNamespace(), "Fixture question", _CHAT_MODEL, _runtime_agent_kwargs(runtime),
    )
    agent = AIAgent(model=route["model"], **route["runtime"], quiet_mode=True,
                    skip_memory=True, skip_context_files=True, enabled_toolsets=[])
    try:
        assert agent.run_conversation("Fixture question")["final_response"] == "ok"
    finally:
        agent.close()

    [request] = transport
    assert str(request.url) == f"{BASE_URL}/chat/completions"
    assert request.headers["authorization"] == f"Bearer {_PROFILE_KEY}"


@pytest.mark.parametrize("model", [_CHAT_MODEL, _MESSAGES_MODEL, "gpt-5.5"])
def test_revoked_panel_go_session_refuses_the_next_turn_before_http(transport, tmp_path, monkeypatch, model):
    from hermes_runtime.standalone.panel_subscriptions import Subscriptions
    from providers.opencode_go import PanelGoCredentialError

    agent = _go_agent(model)
    service = Subscriptions(tmp_path, SimpleNamespace())
    monkeypatch.setattr(service, "_request", lambda _path: {})
    monkeypatch.setattr(service, "_claude", dict)
    try:
        _select_managed(tmp_path)
        assert service.disconnect(PROVIDER) == {"disconnected": True}
        assert KEY_ENV not in (tmp_path / ".env").read_text()
        with pytest.raises(PanelGoCredentialError, match="OpenCode Go is disconnected"):
            agent.run_conversation("Fixture question")
        assert not agent.api_key
        assert agent.client is None and agent._anthropic_client is None
        assert not agent._primary_runtime.get("api_key")
        assert transport == []
    finally:
        agent.close()
