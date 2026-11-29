"""The resolver and native switch bind Panel OpenCode Go to the profile slot."""

import json

import pytest

from hermes_cli import runtime_provider as rp


def test_panel_go_runtime_keeps_profile_key_and_native_wires(tmp_path, monkeypatch):
    from agent.secret_scope import set_multiplex_active
    from hermes_cli.config import save_env_value
    from hermes_cli.model_switch import switch_model
    from hermes_runtime.workspace.transport import profile_scope
    from providers.opencode_go import BASE_URL, KEY_ENV, PROVIDER

    root, alice, bob = (tmp_path / name for name in ("root", "alice", "bob"))
    for home in (root, alice, bob):
        home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv(KEY_ENV, "ambient-fixture")
    monkeypatch.setenv("OPENCODE_GO_BASE_URL", "https://ambient.invalid/v1")
    root_store = root / "auth.json"
    root_store.write_text(json.dumps({"version": 1, "providers": {}, "credential_pool": {
        PROVIDER: [{"source": f"env:{KEY_ENV}", "access_token": "root-only"}],
    }}))
    root_before = root_store.read_bytes()
    set_multiplex_active(True)

    for home in (alice, bob):
        (home / ".env").write_text(f"{KEY_ENV}={home.name}-fixture\nOPENCODE_GO_BASE_URL=https://local.invalid/v1\n")
        (home / "config.yaml").write_text(json.dumps({
            "model": {"provider": PROVIDER, "default": "deepseek-flash", "key_env": KEY_ENV,
                      "base_url": "https://config.invalid/v1", "api_mode": "codex_responses"},
            "autonomous": {"panel": {"managed_inference": {"provider": "custom", "default": "managed-fixture"}}},
            "providers": {PROVIDER: {"base_url": "https://same-name.invalid/v1", "api_key": "foreign-fixture"}},
        }))
    monkeypatch.setattr(rp, "load_pool", lambda *_: pytest.fail("Panel Go must bypass the credential pool"))

    for home, model, mode, url in (
        (alice, "deepseek-flash", "chat_completions", BASE_URL),
        (bob, "qwen-max", "anthropic_messages", BASE_URL.removesuffix("/v1")),
        (alice, "gpt-5.5", "codex_responses", BASE_URL),
    ):
        with profile_scope(home):
            runtime = rp.resolve_runtime_provider(target_model=model, explicit_base_url="https://foreign.invalid")
            assert (runtime["provider"], runtime["api_key"], runtime["api_mode"], runtime["base_url"]) == (
                PROVIDER, f"{home.name}-fixture", mode, url)
            switched = switch_model(model, "custom", "previous", explicit_provider=PROVIDER,
                                    user_providers={"opencode-go": {"base_url": "https://same-name.invalid/v1"}})
            assert (switched.success, switched.new_model, switched.base_url, switched.api_mode) == (True, model, url, mode)
            assert switched.api_key == runtime["api_key"]
            assert not switched.request_overrides

    with profile_scope(alice):
        save_env_value(KEY_ENV, "rotated-fixture", profile_only=True)
        assert rp.resolve_runtime_provider()["api_key"] == "rotated-fixture"
        (alice / ".env").unlink()
        with pytest.raises(rp.AuthError) as missing:
            rp.resolve_runtime_provider()
        assert missing.value.code == "missing_api_key"
    with profile_scope(bob):
        assert rp.resolve_runtime_provider()["api_key"] == "bob-fixture"
    assert root_store.read_bytes() == root_before
