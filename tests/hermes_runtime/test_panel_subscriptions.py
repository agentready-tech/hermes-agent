"""Customer subscription isolation, native login reuse and model-route preservation."""

import asyncio
import copy
import json
from pathlib import Path

import pytest

from hermes_runtime.standalone.panel_subscriptions import CLAUDE, Subscriptions


@pytest.fixture
def service(tmp_path, monkeypatch):
    home = tmp_path / "customer"
    home.mkdir()
    route = {"provider": "custom", "default": "managed-model", "base_url": "https://panel.invalid/app/api/agents/env_fixture/inference/v1", "key_env": "AGENTSEE_INFERENCE_KEY", "api_mode": "chat_completions"}
    config = {"model": route, "terminal": {"backend": "kubernetes", "kubernetes_pod": "sandbox-0"},
        "autonomous": {"panel": {"url": "https://panel.invalid", "environment_id": "env_fixture"}},
        "stt": {"enabled": True}, "agent": {"continuation_guard": {"enabled": True}}}
    calls = []

    class Auth:
        gateway_owned = False

        def rpc_connection(self):
            return self.rpc_url(), {}

        def authenticated_request(self, path, payload=None, method=None):
            self.rpc_url()
            return self.request(path, payload, method)

        def rpc_url(self):
            return "ws://127.0.0.1:9/api/ws"

        def request(self, path, payload=None, method=None):
            calls.append((path, payload, method))
            if path == "/api/providers/oauth":
                return {"providers": [{"id": "openai-codex", "status": {"logged_in": True, "token_preview": "private-preview", "account_email": "private-email"}}]}
            if path.endswith("/start"):
                return {"session_id": "own-session", "verification_url": "https://auth.openai.com/codex/device", "user_code": "fixture-code", "access_token": "must-not-leave-hermes"}
            if "/poll/" in path:
                return {"status": "approved", "error_message": "private", "account_email": "private"}
            return {"ok": True}

    value = Subscriptions(home, Auth())
    (home / "config.yaml").write_text(json.dumps(config))
    write = value._write
    def persist(data):
        write(data)
        config.clear()
        config.update(copy.deepcopy(data))
    monkeypatch.setattr(value, "_config", lambda: copy.deepcopy(config))
    monkeypatch.setattr(value, "_write", persist)
    monkeypatch.setattr(value, "_claude", lambda: {"available": True, "logged_in": True, "plan": "private-plan"})
    monkeypatch.setattr("hermes_cli.models.cached_provider_model_ids", lambda *_args, **_kwargs: ["model-live"])
    return value, config, calls


def test_login_is_native_scoped_cancellable_and_never_leaks_credentials(service):
    value, config, calls = service
    before = copy.deepcopy(config)
    assert "private" not in json.dumps(value.status())
    start = value.start("openai")
    assert start["flow"] == "device_code"
    assert "access_token" not in start
    with pytest.raises(ValueError, match="истёк"):
        value.poll("claude", start["sessionId"])
    assert value.poll("openai", start["sessionId"]) == {"sessionId": "own-session", "status": "approved"}
    value.cancel("openai", start["sessionId"])
    assert calls[-1] == ("/api/providers/oauth/sessions/own-session", None, "DELETE")
    assert config == before, "Connecting a subscription must not select a provider"
    assert value.models("openai") == {"models": [{"id": "model-live", "label": "model-live"}]}


@pytest.mark.parametrize("gateway_owned", [False, True])
def test_subscription_switch_and_return_use_native_home_without_a_prompt(service, gateway_owned):
    async def exercise():
        from websockets.asyncio.server import serve
        value, config, _ = service
        before = copy.deepcopy(config)
        value.auth.gateway_owned = gateway_owned
        received = []

        async def native(socket):
            async for raw in socket:
                request = json.loads(raw)
                received.append(request)
                result = {"session_id": "native-home", "messages": [{"text": "private-history"}]} if request["method"] == "session.resume" else {"deferred": True}
                await socket.send(json.dumps({"id": request["id"], "result": result}))

        async with serve(native, "127.0.0.1", 0) as server:
            value.auth.rpc_url = lambda: f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/api/ws"
            assert await value.select("claude", "opus-5.5", True) == {"saved": True, "deferred": True}
            assert config["model"] == {"provider": "claude-subscription-directsdk-experimental", "default": "opus-5.5"}
            assert config["fallback_providers"][0]["key_env"] == "AGENTSEE_INFERENCE_KEY"
            with pytest.raises(ValueError, match="Сначала выберите"):
                value.disconnect("claude")
            await value.select("managed", None, False)
        assert config["model"] == before["model"]
        for key in ("terminal", "agent", "stt"):
            assert config[key] == before[key]
        assert config["fallback_providers"] == []
        if gateway_owned:
            assert received == []
            assert config["autonomous"]["panel"]["model_selection_revision"]
        else:
            assert {row["method"] for row in received} == {"session.resume", "config.set"}
            assert all(row["params"]["session_id"] in {"agentready_home", "native-home"} for row in received)
            assert received[-1]["params"]["value"] == "managed-model --provider custom"
            resumes = [row['params'] for row in received if row['method'] == 'session.resume']
            assert all('source' in params and 'close_on_disconnect' in params for params in resumes)

    asyncio.run(exercise())


def test_managed_route_is_bound_to_the_customer_and_rejects_flags(service):
    value, config, _ = service
    original = copy.deepcopy(config)
    with pytest.raises(ValueError, match="корректный ID"):
        asyncio.run(value.select("openai", "model --provider custom", False))
    assert config == original
    config["model"]["base_url"] = "https://panel.invalid/app/api/agents/another-customer/inference/v1"
    foreign = copy.deepcopy(config)
    assert value.status()["managedFallback"] is False
    with pytest.raises(ValueError, match="базовым инференсом"):
        asyncio.run(value.select("managed", None, False))
    with pytest.raises(ValueError, match="базовым инференсом"):
        asyncio.run(value.select("claude", "opus-5.5", True))
    assert config == foreign


@pytest.mark.parametrize("managed_profile", [False, True])
def test_claude_reconnect_uses_the_profile_login_and_keeps_inference_routes(service, monkeypatch, managed_profile):
    value, config, _ = service
    directory = value.home / "provider-auth" / "claude"
    directory.mkdir(parents=True)
    if managed_profile:
        config["autonomous"]["panel"]["managed_inference"] = config["model"]
    config["model"] = {"provider": CLAUDE, "default": "claude-opus-5-5[1m]"}
    config["fallback_providers"] = [{"provider": "openai-codex", "model": "gpt-6.1-sol"}]
    config["plugins"] = {"entries": {CLAUDE: {"settings": {"claude_config_dir": str(directory)}}}}
    before = copy.deepcopy(config)
    (value.home / "config.yaml").write_text(json.dumps(config))
    signed_in = False

    class ClaudeProfile:
        def setup_status(self):
            from hermes_constants import get_hermes_home
            assert get_hermes_home() == value.home
            return {"available": True, "logged_in": signed_in, "login_command": ["claude", "auth", "login"]}

    class Login:
        def __init__(self, command, env, cwd):
            assert command == ["claude"]
            assert Path(env["HERMES_HOME"]) == value.home
            assert Path(env["CLAUDE_CONFIG_DIR"]) == directory
            assert Path(cwd) == value.home

        def view(self):
            return {"status": "approved" if signed_in else "pending"}

    monkeypatch.setattr("providers.get_provider_profile", lambda _provider: ClaudeProfile())
    monkeypatch.setattr(value, "_claude", Subscriptions._claude.__get__(value))
    monkeypatch.setattr("hermes_runtime.standalone.panel_claude_login.ClaudeLogin", Login)
    status = value.status()
    assert status["selected"] == "claude"
    assert status["model"] == config["model"]["default"]
    assert status["managedFallback"] is False
    assert status["providers"][0] == {"id": "claude", "available": True, "connected": False}
    login = value.start("claude")
    assert login["status"] == "pending"
    signed_in = True
    assert value.poll("claude", login["sessionId"])["status"] == "approved"
    assert value.status()["providers"][0]["connected"] is True
    assert value.models("claude") == {"models": [{"id": "model-live", "label": "model-live"}]}
    assert config == before
    assert not (value.home / "subscriptions").exists()


def test_claude_login_only_exports_the_official_authorization_url():
    from hermes_runtime.standalone.panel_claude_login import authorization_url
    current = "https://claude.com/cai/oauth/authorize?state=fixture"
    assert authorization_url(f"If the browser didn't open, visit: {current}\nPaste code here if prompted > ") == current
    assert authorization_url("https://claude.com.evil.invalid/cai/oauth/authorize?state=fixture") is None
    assert authorization_url("https://claude.com/other?state=fixture") is None
    assert authorization_url("https://fixture@claude.com/cai/oauth/authorize?state=fixture") is None
    assert authorization_url("private https://evil.invalid/oauth/authorize?token=private") is None
    assert authorization_url("https://claude.ai.evil.invalid/oauth/authorize?code=private") is None
    assert authorization_url("https://claude.ai/oauth/authorize?state=fixture") == "https://claude.ai/oauth/authorize?state=fixture"


def test_claude_code_owns_code_exchange_and_cancellation(tmp_path):
    import os
    import sys
    from hermes_runtime.standalone.panel_claude_login import ClaudeLogin
    child = tmp_path / "native_cli.py"
    child.write_text("import sys\nfrom pathlib import Path\nassert sys.argv[1:] == ['auth','login','--claudeai']\nprint('https://claude.com/cai/oauth/authorize?state=fixture',flush=True)\ncode=input()\nassert code=='fixture+/=#state'\nassert not sys.stdin.read()\nPath('native-credential-fixture').write_text('native-owned')\n")
    login = ClaudeLogin([sys.executable, str(child)], os.environ, str(tmp_path))
    try:
        assert login.ready.wait(5)
        assert login.view()["url"] == "https://claude.com/cai/oauth/authorize?state=fixture"
        with pytest.raises(ValueError):
            login.submit("fixture\nsecond-line")
        login.submit("fixture+/=#state")
        assert login.view()["submitted"] is True
        # A reconnect can retry confirmation after losing the first acknowledgement.
        login.submit("fixture+/=#state")
        login.process.stdin.close()
        login.process.wait(timeout=5)
        assert login.view() == {"status": "approved"}
        assert (tmp_path / "native-credential-fixture").read_text() == "native-owned"
    finally:
        login.cancel()
    abandoned = ClaudeLogin([sys.executable, str(child)], os.environ, str(tmp_path))
    assert abandoned.ready.wait(5)
    abandoned.cancel()
    assert abandoned.process.poll() is not None
    assert abandoned.view() == {"status": "cancelled"}


def go_http_response(data):
    from io import BytesIO

    response = BytesIO(json.dumps(data).encode())
    response.status = 200
    return response


@pytest.mark.asyncio
async def test_go_rpc_validates_live_and_isolates_credential_lifecycle(service, tmp_path, monkeypatch, caplog):
    import os
    from urllib.error import HTTPError

    from agent.secret_scope import load_env_file, set_multiplex_active
    from hermes_runtime.standalone.panel_subscriptions import GoSubscriptionError
    from providers.opencode_go import BASE_URL, CAPABILITY, KEY_ENV, PROVIDER

    value, config, _ = service
    value.auth.gateway_owned = True
    env_path = value.home / ".env"
    env_path.write_text(f"OTHER=keep\n{KEY_ENV}=previous-fixture\nexport {KEY_ENV} = duplicate-fixture\n")
    env_path.chmod(0o644)
    root = tmp_path / "launch"
    root.mkdir()
    root_env = root / ".env"
    root_env.write_text(f"{KEY_ENV}=neighbor-fixture\n")
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv(KEY_ENV, "ambient-fixture")
    set_multiplex_active(True)

    key = r'''fixture+#"'$'''
    original = env_path.read_bytes()
    upstream_status = 200
    catalog = [
        {"id": "opencode-go/deepseek-flash", "type": "chat", "name": "  DeepSeek\0 Flash "},
        {"id": "deepseek-flash", "type": "chat", "name": "duplicate"},
        {"id": "ox-alpha-free", "type": "chat"},
        {"id": "route", "type": "decision"},
        {"id": "embed", "type": "embedding"},
        {"id": "unknown"},
        {"id": " invalid id ", "type": "chat"},
        {"id": "glm-5", "type": "chat", "name": 123},
        {"id": "empty-label", "type": "chat", "name": "\u200b\t"},
        *({"id": f"model-{i}", "type": "chat"} for i in range(205)),
    ]
    requests = []

    def upstream(req, *, timeout, follow_redirects, ssl_context):
        assert req.get_method() == "GET"
        assert req.full_url in {BASE_URL + "/usage", BASE_URL + "/models"}
        assert req.get_header("Authorization") == f"Bearer {key}"
        assert 0 < timeout <= 5 and not follow_redirects
        assert ssl_context.check_hostname
        requests.append(req.full_url)
        if upstream_status is None:
            raise TimeoutError("fixture upstream details")
        if upstream_status != 200:
            raise HTTPError(req.full_url, upstream_status, "fixture upstream details", {}, go_http_response({"not-public": key}))
        if req.full_url.endswith("/usage"):
            return go_http_response(usage)
        return go_http_response({"data": catalog})

    async def rpc(action, **params):
        return await value.handle(f"subscriptions.{action}", {"provider": PROVIDER, **params}, go_opted_in=True)

    monkeypatch.setattr("hermes_cli.urllib_security.open_credentialed_url", upstream)
    status = await value.handle("subscriptions.status", {"capability": CAPABILITY})
    assert status["providers"][-1] == {"id": PROVIDER, "available": True, "connected": True, "capability": CAPABILITY}

    for bad in ("", "a b", "terminal\n", "é", "a" * 4097):
        with pytest.raises(GoSubscriptionError) as exc:
            await rpc("connect", apiKey=bad)
        assert exc.value.code == -32602
    with pytest.raises(GoSubscriptionError) as exc:
        await value.handle("subscriptions.connect", {"provider": PROVIDER, "apiKey": key})
    assert exc.value.reason == "go_unsupported"
    assert not requests

    usage = {"usage": {"rolling": {"percent": 100}}}
    for upstream_status, expected in ((401, 401), (403, 403), (302, 503), (429, 503), (500, 503), (None, 503)):
        with pytest.raises(GoSubscriptionError) as exc:
            await rpc("connect", apiKey=key)
        assert exc.value.code == expected
        assert "fixture upstream details" not in str(exc.value)
        assert env_path.read_bytes() == original
        assert config["model"]["default"] == "managed-model"
    upstream_status = 200
    usage = {"unexpected": True}
    with pytest.raises(GoSubscriptionError, match="проверить"):
        await rpc("connect", apiKey=key)
    usage = {"usage": {}}

    from hermes_cli import config as config_module

    replace_env = config_module.atomic_replace
    before_publish = []

    def observe_temp_mode(src, dst):
        if dst == env_path:
            before_publish.append(Path(src).stat().st_mode & 0o777)
        return replace_env(src, dst)

    monkeypatch.setattr(config_module, "atomic_replace", observe_temp_mode)
    config["fallback_providers"] = [{"provider": "openai-codex", "model": "old-fixture"}]
    assert await rpc("connect", apiKey=key) == {"connected": True}
    assert os.environ[KEY_ENV] == "ambient-fixture"
    assert load_env_file(env_path) == {KEY_ENV: key, "OTHER": "keep"}
    assert env_path.read_text().count(KEY_ENV + "=") == 1
    assert "duplicate-fixture" not in env_path.read_text()
    assert env_path.stat().st_mode & 0o777 == 0o600
    assert before_publish == [0o600]
    assert not (value.home / "auth.json").exists()

    models = (await rpc("models"))["models"]
    assert len(models) == 200
    assert models[:3] == [
        {"id": "deepseek-flash", "label": "DeepSeek Flash"}, {"id": "glm-5", "label": "glm-5"},
        {"id": "empty-label", "label": "empty-label"},
    ]
    saved_managed = copy.deepcopy(config["model"])
    upstream_status = 503
    with pytest.raises(GoSubscriptionError, match="загрузить модели"):
        await rpc("select", model="deepseek-flash", managedFallback=False)
    assert config["model"] == saved_managed
    upstream_status = 200
    with pytest.raises(GoSubscriptionError, match="каталоге"):
        await rpc("select", model="not-listed", managedFallback=False)
    with pytest.raises(GoSubscriptionError) as bad_fallback:
        await rpc("select", model="deepseek-flash", managedFallback=True)
    assert bad_fallback.value.code == -32602

    assert await rpc("select", model="deepseek-flash", managedFallback=False) == {"saved": True, "deferred": True}
    assert config["model"] == {"provider": PROVIDER, "default": "deepseek-flash", "key_env": KEY_ENV}
    assert config["fallback_providers"] == []
    assert config["autonomous"]["panel"]["managed_inference"] == saved_managed
    legacy = await value.handle("subscriptions.status", {})
    assert not legacy["selected"] and not legacy["model"] and not legacy["managedFallback"]
    assert all(card["id"] != PROVIDER for card in legacy["providers"])
    with pytest.raises(GoSubscriptionError) as selected:
        await rpc("disconnect")
    assert selected.value.reason == "active_source"

    await value.select("managed", None, False)
    assert config["model"] == saved_managed
    config["providers"] = {PROVIDER: {"api_key": key}, "other": {"api_key": "another-fixture"}}
    from hermes_cli.config import atomic_config_replace, read_user_config_raw
    atomic_config_replace(value.home / "config.yaml", config)
    auth = value.home / "auth.json"
    source = f"env:{KEY_ENV}"
    manual = {"source": "manual", "access_token": "keep-fixture"}
    store = {"version": 1, "providers": {}, "credential_pool": {PROVIDER: [{"source": source, "access_token": key}, manual]}}
    auth.write_text(json.dumps(store))
    (root / "auth.json").write_text(json.dumps(store))
    root_auth = (root / "auth.json").read_bytes()
    cache = value.home / "provider_models_cache.json"
    cache.write_text(json.dumps({PROVIDER: {"at": 1}, "openai": {"at": 2}}))
    root_cache = root / cache.name
    root_cache.write_text(cache.read_text())
    for _ in range(2):
        assert await rpc("disconnect") == {"disconnected": True}
    assert load_env_file(env_path) == {"OTHER": "keep"}
    assert env_path.stat().st_mode & 0o777 == 0o600
    assert before_publish == [0o600, 0o600]
    cleaned = read_user_config_raw(value.home / "config.yaml")
    assert cleaned["model"] == saved_managed
    assert cleaned["providers"] == {PROVIDER: {}, "other": {"api_key": "another-fixture"}}
    assert json.loads(auth.read_text())["credential_pool"][PROVIDER] == [manual]
    assert json.loads(auth.read_text())["suppressed_sources"][PROVIDER] == [source]
    assert json.loads(cache.read_text()) == {"openai": {"at": 2}}
    assert load_env_file(root_env) == {KEY_ENV: "neighbor-fixture"}
    assert (root / "auth.json").read_bytes() == root_auth
    assert PROVIDER in json.loads(root_cache.read_text())
    assert os.environ[KEY_ENV] == "ambient-fixture"
    assert key not in caplog.text and "fixture upstream details" not in caplog.text


@pytest.mark.asyncio
async def test_go_refuses_unmanaged_route_and_unconfirmed_standalone_model(service, monkeypatch):
    from websockets.asyncio.server import serve
    from providers.opencode_go import PROVIDER

    value, config, _ = service
    monkeypatch.setattr(value, "_go_models", lambda: [{"id": "deepseek-flash", "label": "DeepSeek"}])
    managed = copy.deepcopy(config["model"])
    config["model"] = {"provider": "custom", "default": "unmanaged"}
    with pytest.raises(ValueError, match="базовым инференсом"):
        await value.select(PROVIDER, "deepseek-flash", False)
    config["model"] = managed

    async def native(socket):
        async for raw in socket:
            req = json.loads(raw)
            result = {"session_id": "native-home"} if req["method"] == "session.resume" else {
                "deferred": False, "value": "wrong-model",
            }
            await socket.send(json.dumps({"id": req["id"], "result": result}))

    async with serve(native, "127.0.0.1", 0) as server:
        value.auth.rpc_url = lambda: f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/api/ws"
        with pytest.raises(ValueError, match="не переключён"):
            await value.select(PROVIDER, "deepseek-flash", False)


@pytest.mark.asyncio
async def test_panel_go_key_stays_private_on_restart_and_disconnect(service, monkeypatch):
    import os

    from hermes_cli import env_loader
    from providers.opencode_go import KEY_ENV, PROVIDER

    value, _, _ = service
    value.auth.gateway_owned = True
    monkeypatch.setenv("HERMES_HOME", str(value.home))
    monkeypatch.delenv(KEY_ENV, raising=False)
    monkeypatch.setattr(env_loader, "_DOTENV_PUBLISHED", {})
    monkeypatch.setattr("hermes_cli.urllib_security.open_credentialed_url",
                        lambda *_a, **_k: go_http_response({"usage": {}}))
    assert await value.handle("subscriptions.connect", {"provider": PROVIDER, "apiKey": "fixture-key"},
                              go_opted_in=True) == {"connected": True}

    # Launch while Go is connected and the original managed route is still selected.
    assert env_loader.load_hermes_dotenv(hermes_home=value.home, load_external_secrets=False)
    assert KEY_ENV not in os.environ
    monkeypatch.setattr(value, "_go_models", lambda: [{"id": "glm-5", "label": "GLM"}])
    await value.select(PROVIDER, "glm-5", False)
    env_loader.load_hermes_dotenv(hermes_home=value.home, load_external_secrets=False)
    assert KEY_ENV not in os.environ
    await value.select("managed", None, False)
    assert value.disconnect(PROVIDER) == {"disconnected": True}
    assert KEY_ENV not in os.environ
    assert KEY_ENV not in (value.home / ".env").read_text()


@pytest.mark.asyncio
async def test_go_selection_excludes_legacy_fallback_from_effective_chain(service, monkeypatch):
    from hermes_cli.fallback_config import get_fallback_chain

    value, config, _ = service
    value.auth.gateway_owned = True
    config["fallback_model"] = {"provider": "openai-codex", "model": "legacy-fallback"}
    assert get_fallback_chain(config) == [config["fallback_model"]]
    monkeypatch.setattr(value, "_go_models", lambda: [{"id": "glm-5", "label": "GLM"}])
    await value.select("opencode-go", "glm-5", False)
    assert get_fallback_chain(value._config()) == []
    await value.select("managed", None, False)
    assert get_fallback_chain(value._config()) == [config["fallback_model"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("default", [None, "", " ", "two models", 42])
async def test_go_selection_requires_a_valid_managed_default(service, monkeypatch, default):
    value, config, _ = service
    value.auth.gateway_owned = True
    config["autonomous"]["panel"]["managed_inference"] = {**config["model"], "default": default}
    if default is None:
        config["autonomous"]["panel"]["managed_inference"].pop("default")
    before = copy.deepcopy(config)
    monkeypatch.setattr(value, "_go_models", lambda: [{"id": "glm-5", "label": "GLM"}])
    for provider, model in (("opencode-go", "glm-5"), ("managed", None)):
        with pytest.raises(ValueError, match="базовым инференсом"):
            await value.select(provider, model, False)
    assert config == before


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["connect", "models"])
async def test_go_rejects_oversized_body_without_content_length(service, monkeypatch, action):
    from hermes_runtime.standalone.panel_subscriptions import GoSubscriptionError
    from providers.opencode_go import KEY_ENV

    value, _, _ = service
    env_path = value.home / ".env"
    env_path.write_text(f"{KEY_ENV}=existing-fixture\n")
    requested = []

    class Stream:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self, size=-1):
            requested.append(size)
            assert 0 < size < 2 * 1024 * 1024
            return b" " * size

    monkeypatch.setattr("hermes_cli.urllib_security.open_credentialed_url", lambda *_a, **_k: Stream())
    params = {"provider": "opencode-go"}
    if action == "connect":
        params["apiKey"] = "replacement-fixture"
    with pytest.raises(GoSubscriptionError) as unavailable:
        await value.handle(f"subscriptions.{action}", params, go_opted_in=True)
    assert unavailable.value.code == 503
    assert len(requested) == 1
    assert env_path.read_text() == f"{KEY_ENV}=existing-fixture\n"
