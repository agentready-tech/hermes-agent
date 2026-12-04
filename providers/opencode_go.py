"""OpenCode Go's canonical endpoint and its Panel-managed route identity."""

import re

PROVIDER = "opencode-go"
KEY_ENV = "OPENCODE_GO_API_KEY"
BASE_URL = "https://opencode.ai/zen/go/v1"
CAPABILITY = "opencode-go-v1"
RUNTIME_SOURCE = "panel-opencode-go"
_MODEL_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._/\[\]:-]{0,159}")
_API_KEY = re.compile(r"[!-~]{1,4096}")
# The AgentSee inference proxy behind the managed Panel address routes each conversation branch on this header.
MANAGED_SESSION_HEADER = "X-AgentSee-Session-Id"


class PanelGoCredentialError(ValueError):
    """The current Panel Go route no longer has a profile credential."""


def valid_model_id(value) -> bool:
    return isinstance(value, str) and bool(_MODEL_ID.fullmatch(value))


def valid_api_key(value) -> bool:
    return isinstance(value, str) and bool(_API_KEY.fullmatch(value))


def panel_settings(config: dict) -> dict:
    autonomous = config.get("autonomous")
    panel = autonomous.get("panel") if isinstance(autonomous, dict) else None
    return panel if isinstance(panel, dict) else {}


def panel_managed_inference(config: dict) -> dict | None:
    route = panel_settings(config).get("managed_inference")
    return route if isinstance(route, dict) and route else None


def managed_inference_base_url(config: dict) -> str | None:
    """The profile's own managed inference address, ``{panel}/app/api/agents/{environment}/inference/v1``."""
    panel = panel_settings(config)
    url, environment = panel.get("url"), panel.get("environment_id")
    if not isinstance(url, str) or not url.strip() or not isinstance(environment, str) or not environment:
        return None
    return f"{url.rstrip('/')}/app/api/agents/{environment}/inference/v1"


def is_managed_inference_endpoint(base_url: str | None, config: dict | None = None) -> bool:
    """True when *base_url* is this profile's managed inference address."""
    if not base_url:
        return False
    if config is None:
        from hermes_cli.config import load_config_readonly

        config = load_config_readonly()
    expected = managed_inference_base_url(config)
    return expected is not None and str(base_url).rstrip("/") == expected


def managed_panel_route(config: dict) -> dict | None:
    expected = managed_inference_base_url(config)
    if expected is None:
        return None
    route = panel_settings(config).get("managed_inference") or config.get("model")
    if (isinstance(route, dict) and route.get("provider") == "custom" and route.get("base_url") == expected
            and route.get("key_env") == "AGENTSEE_INFERENCE_KEY" and valid_model_id(route.get("default"))):
        return route
    return None


def selected_panel_managed_route(config: dict) -> dict | None:
    """The saved managed binding, once it is also the profile's selected route."""
    selected = config.get("model")
    managed = managed_panel_route(config) if panel_managed_inference(config) else None
    if managed is not None and isinstance(selected, dict) and all(
        managed.get(field) == selected.get(field)
        for field in ("provider", "default", "base_url", "key_env", "api_mode")
    ):
        return managed
    return None


def panel_go_turn_key(runtime: dict) -> str | None:
    """Return the live route's credential, or None when the turn does not own a Panel Go route."""
    if runtime.get("source") != RUNTIME_SOURCE or runtime.get("provider") != PROVIDER:
        return None
    key = runtime.get("api_key")
    return key if isinstance(key, str) else ""


def profile_go_key() -> str:
    from agent.secret_scope import load_env_file
    from hermes_cli.config import get_env_path

    return load_env_file(get_env_path()).get(KEY_ENV, "")


def is_panel_go_route(config: dict) -> bool:
    route = config.get("model")
    return (isinstance(route, dict) and route.get("provider") == PROVIDER
            and route.get("key_env") == KEY_ENV and panel_managed_inference(config) is not None)


def uses_panel_go_credentials(provider: str) -> bool:
    if provider != PROVIDER:
        return False
    from hermes_cli.config import load_config_readonly

    return is_panel_go_route(load_config_readonly())


def is_panel_go_endpoint(base_url: str | None) -> bool:
    return str(base_url or "").rstrip("/") in {BASE_URL, BASE_URL.removesuffix("/v1")} and uses_panel_go_credentials(PROVIDER)
