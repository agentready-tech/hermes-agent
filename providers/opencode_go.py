"""OpenCode Go's canonical endpoint and its Panel-managed route identity."""

import re

PROVIDER = "opencode-go"
KEY_ENV = "OPENCODE_GO_API_KEY"
BASE_URL = "https://opencode.ai/zen/go/v1"
CAPABILITY = "opencode-go-v1"
RUNTIME_SOURCE = "panel-opencode-go"
_MODEL_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._/\[\]:-]{0,159}")
_API_KEY = re.compile(r"[!-~]{1,4096}")


def valid_model_id(value) -> bool:
    return isinstance(value, str) and bool(_MODEL_ID.fullmatch(value))


def valid_api_key(value) -> bool:
    return isinstance(value, str) and bool(_API_KEY.fullmatch(value))


def panel_managed_inference(config: dict) -> dict | None:
    autonomous = config.get("autonomous")
    panel = autonomous.get("panel") if isinstance(autonomous, dict) else None
    route = panel.get("managed_inference") if isinstance(panel, dict) else None
    return route if isinstance(route, dict) and route else None


def is_panel_go_route(config: dict) -> bool:
    route = config.get("model")
    return (isinstance(route, dict) and route.get("provider") == PROVIDER
            and route.get("key_env") == KEY_ENV and panel_managed_inference(config) is not None)


def uses_panel_go_credentials(provider: str) -> bool:
    if provider != PROVIDER:
        return False
    from hermes_cli.config import load_config_readonly

    return is_panel_go_route(load_config_readonly())
