"""OpenCode provider profiles (Zen + Go).

Both route api_mode per model in core; these profiles carry the
chat_completions reasoning translations (GLM-5.2, Kimi K2, DeepSeek, Ox Alpha).
"""

import json
import ssl
import unicodedata
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import Request
from typing import Any

from agent import reasoning_effort as re_
from hermes_cli.version_info import get_version_info
from providers import register_provider
from providers.base import ProviderProfile
from providers.opencode_go import BASE_URL as GO_BASE_URL, KEY_ENV as GO_KEY_ENV, PROVIDER as GO_PROVIDER
from datetime import UTC

# Attribution headers (same values as OpenRouter / Vercel / Fireworks); via
# default_headers so they survive model switches and credential rotation.
_ATTRIBUTION_HEADERS = {
    "HTTP-Referer": "https://hermes-agent.nousresearch.com",
    "X-Title": "Hermes Agent",
    "User-Agent": f"HermesAgent/{get_version_info().base_version}",
}


def _flat_model_name(model: str | None) -> str:
    """Bare OpenCode model ID, tolerating aggregator prefixes."""
    return (model or "").strip().rsplit("/", 1)[-1].lower()


# Version-less DeepSeek ids that still carry the thinking/effort knobs on this wire: the retired
# ``deepseek-reasoner`` alias and the canonical ``deepseek-flash`` (2026-09 Flash refresh), for
# which the Go relay honours the same top-level ``reasoning_effort``/``thinking`` contract.
_THINKING_CAPABLE_IDS: frozenset[str] = frozenset({"deepseek-reasoner", "deepseek-flash"})


def _is_deepseek_thinking_model(model: str | None) -> bool:
    m = _flat_model_name(model)
    return (m.startswith("deepseek-v") and not m.startswith("deepseek-v3")) or m in _THINKING_CAPABLE_IDS


def _is_glm_5_2_model(model: str | None) -> bool:
    """GLM-5.2 across alias spellings (glm-5.2 / glm-5-2 / glm-5p2)."""
    m = _flat_model_name(model)
    return any(token in m for token in ("glm-5.2", "glm-5-2", "glm-5p2"))


_GO_RESPONSE_LIMIT = 1024 * 1024


class _GoHTTPError(ValueError):
    def __init__(self, status: int):
        super().__init__("OpenCode Go request failed")
        self.status = status


class OpenCodeGoProfile(ProviderProfile):
    """OpenCode Go - model-specific reasoning controls."""

    # The relay's default max_tokens (262144) exceeds what Xiaomi accepts for
    # mimo-v2.5-pro and 400s; keys are normalized via _flat_model_name().
    _MODEL_MAX_TOKENS: dict[str, int] = {"mimo-v2.5-pro": 131072}

    def get_max_tokens(self, model: str | None) -> int | None:
        cap = self._MODEL_MAX_TOKENS.get(_flat_model_name(model))
        return self.default_max_tokens if cap is None else cap

    def _get_go_json(self, path: str, api_key: str, *, timeout: float = 5.0) -> dict[str, Any]:
        from hermes_cli.urllib_security import open_credentialed_url

        request = Request(f"{GO_BASE_URL}/{path}", headers={
            **_ATTRIBUTION_HEADERS, "Authorization": f"Bearer {api_key}", "Accept": "application/json",
        })
        try:
            with open_credentialed_url(
                request, timeout=timeout, follow_redirects=False, ssl_context=ssl.create_default_context(),
            ) as response:
                if response.status != 200:
                    raise ValueError("Unexpected OpenCode Go response")
                body = response.read(_GO_RESPONSE_LIMIT + 1)
                if len(body) > _GO_RESPONSE_LIMIT:
                    raise ValueError("OpenCode Go response exceeds the size limit")
                data = json.loads(body)
        except HTTPError as error:
            # Discard the response, request URL and headers at the HTTP boundary.
            error.close()
            raise _GoHTTPError(error.code) from None
        except (HTTPException, OSError, ValueError):
            raise ValueError("OpenCode Go request failed") from None
        if not isinstance(data, dict):
            raise ValueError("Unexpected OpenCode Go response")
        return data

    def _go_usage(self, api_key: str) -> dict[str, Any]:
        usage = self._get_go_json("usage", api_key).get("usage")
        if not isinstance(usage, dict):
            raise ValueError("Unexpected OpenCode Go usage response")
        return usage

    def check_subscription_key(self, api_key: str) -> int:
        """Return a stable status without retaining an upstream exception or response."""
        try:
            self._go_usage(api_key)
        except _GoHTTPError as error:
            return error.status if error.status in (401, 403) else 503
        except (OSError, ValueError):
            return 503
        return 200

    def _go_catalog(self, api_key: str, *, timeout: float = 5.0) -> list:
        items = self._get_go_json("models", api_key, timeout=timeout).get("data")
        if not isinstance(items, list):
            raise ValueError("Unexpected OpenCode Go catalog")
        return items

    def fetch_models(self, *, api_key=None, base_url=None, timeout=8.0):
        if not api_key or (base_url and base_url.rstrip("/") != GO_BASE_URL):
            return super().fetch_models(api_key=api_key, base_url=base_url, timeout=timeout)
        from hermes_cli.chat_catalog import chat_catalog_ids

        try:
            return chat_catalog_ids(self._go_catalog(api_key, timeout=timeout))
        except (OSError, ValueError):
            return None

    def subscription_models(self, api_key: str) -> list[dict[str, str]]:
        from hermes_cli.models import _drop_delisted_opencode_models, normalize_opencode_model_id
        from providers.opencode_go import valid_model_id

        models = {}
        for item in self._go_catalog(api_key):
            if not isinstance(item, dict) or item.get("type") != "chat" or not isinstance(item.get("id"), str):
                continue
            model = normalize_opencode_model_id(GO_PROVIDER, item["id"])
            if (not valid_model_id(model) or model in models
                    or not _drop_delisted_opencode_models(GO_PROVIDER, [model])):
                continue
            name = item.get("name")
            label = "".join(c for c in name if unicodedata.category(c)[0] != "C").strip() if isinstance(name, str) else ""
            models[model] = {"id": model, "label": label or model}
            if len(models) == 200:
                break
        return list(models.values())

    def fetch_account_usage(self, *, base_url: str | None = None, api_key: str | None = None):
        """Go subscription windows for /usage via ``/zen/go/v1/usage`` (anomalyco/opencode#16513).

        Percent-based payload ``{"usage": {"rolling"|"weekly"|"monthly": {"percent", "resetsAt"}}}``.
        Literal endpoint, NOT the runtime base_url: that one loses its /v1 suffix in
        anthropic_messages mode and /usage only exists under /v1.
        """
        from datetime import datetime

        from agent.account_usage import AccountUsageSnapshot, AccountUsageWindow
        from hermes_cli.runtime_provider import resolve_runtime_provider

        runtime = resolve_runtime_provider(requested=self.name, explicit_base_url=base_url, explicit_api_key=api_key)
        token = str(runtime.get("api_key", "") or "").strip()
        if not token:
            return None
        usage = self._go_usage(token)
        windows = []
        for key, label in (("rolling", "Rolling window"), ("weekly", "Weekly"), ("monthly", "Monthly")):
            window = usage.get(key) or {}
            if window.get("percent") is None:
                continue
            reset_raw = str(window.get("resetsAt") or "").replace("Z", "+00:00")
            reset_at = datetime.fromisoformat(reset_raw) if reset_raw else None
            windows.append(AccountUsageWindow(label=label, used_percent=float(window["percent"]), reset_at=reset_at))
        return AccountUsageSnapshot(provider=self.name, source="go_usage_api",
                                    fetched_at=datetime.now(UTC), windows=tuple(windows))

    def build_api_kwargs_extras(
        self, *, reasoning_config: dict | None = None, model: str | None = None, **context
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        if _is_glm_5_2_model(model):
            # Native reasoning_effort knob (high/max); server default when unset/disabled.
            effort = re_.requested_effort(reasoning_config)
            if effort is None or effort == "none":
                return {}, {}
            clamped = re_.clamp_effort(effort, re_.GLM52_EFFORTS, re_.GLM52_OVERRIDES)
            return {}, {"reasoning_effort": clamped if clamped in re_.GLM52_EFFORTS else "high"}
        if _flat_model_name(model).startswith("kimi-k2"):
            if not isinstance(reasoning_config, dict):
                return {}, {}
            return re_.thinking_toggle_extras(reasoning_config, re_.KIMI_K2_EFFORTS)
        if _is_deepseek_thinking_model(model):
            return re_.thinking_toggle_extras(reasoning_config, re_.DEEPSEEK_V4_EFFORTS, re_.DEEPSEEK_V4_OVERRIDES)
        return {}, {}


class OpenCodeZenProfile(ProviderProfile):
    """OpenCode Zen - model-specific reasoning controls."""

    def build_api_kwargs_extras(
        self, *, reasoning_config: dict | None = None, model: str | None = None, **context
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        return re_.ox_alpha_reasoning_extras(reasoning_config, model)


opencode_zen = OpenCodeZenProfile(
    name="opencode-zen", aliases=("opencode", "opencode_zen", "zen"), env_vars=("OPENCODE_ZEN_API_KEY",),
    base_url="https://opencode.ai/zen/v1", default_headers=dict(_ATTRIBUTION_HEADERS),
    default_aux_model="gemini-3-flash",
)

opencode_go = OpenCodeGoProfile(
    name=GO_PROVIDER, aliases=("opencode_go", "go", "opencode-go-sub"), env_vars=(GO_KEY_ENV,),
    base_url=GO_BASE_URL, default_headers=dict(_ATTRIBUTION_HEADERS),
    default_aux_model="glm-5",
    # The Go relay's upstream validates tool content as a strict string: list-type tool
    # content (native vision embeds) 422s with ``messages.N.tool.content.str Input should
    # be a valid string`` (Console Go, #104731) or 400s ``text is not set`` (MiMo, #47026),
    # and the rejected row stays in history so every later call dies too. Images in user
    # messages are fine, so vision itself keeps working via the text-summary downgrade.
    supports_vision_tool_messages=False,
)

register_provider(opencode_zen)
register_provider(opencode_go)
