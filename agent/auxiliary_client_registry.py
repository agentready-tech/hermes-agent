"""``auth_type`` dispatch table for the auxiliary registry branch.

``resolve_registry_client`` routes every
``PROVIDER_REGISTRY`` provider here on its registered ``auth_type``; this table is the
registry twin of the facade's ``_EXPLICIT_PROVIDER_BRANCHES``. Arms late-import the
facade (siblings never form a module-level cycle) so the seam every test patches —
``agent.auxiliary_client.*`` — is the module production reads.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Callable, Dict

if TYPE_CHECKING:
    from agent.auxiliary_client import _ResolveRequest, _ResolveResult

logger = logging.getLogger("agent.auxiliary_client")

# First occurrence surfaces for diagnostics; per-call retries stay silent (the
# contract test_auxiliary_client_resolve_dedup.py pins for every fall-through).
_LOGGED_MINIMAX_ABSENT_KEYS: set = set()
_LOGGED_MINIMAX_UNEXPECTED_KEYS: set = set()


def _resolve_vertex_arm(req: _ResolveRequest) -> _ResolveResult:
    from agent.auxiliary_client import _build_vertex_client, _route_client
    client, final_model = _build_vertex_client(req.provider, req.model)
    return _route_client(req, client, final_model) if client is not None else (None, None)


def _resolve_bedrock_arm(req: _ResolveRequest) -> _ResolveResult:
    from agent.auxiliary_client import _build_bedrock_client, _route_client
    client, final_model = _build_bedrock_client(req.provider, req.model, raw_codex=req.raw_codex)
    return _route_client(req, client, final_model) if client is not None else (None, None)


def _log_once_debug(seen: set, key: str, msg: str, *args: object) -> None:
    if key not in seen:
        seen.add(key)
        logger.debug(msg, *args)


def _resolve_minimax_oauth_arm(req: _ResolveRequest) -> _ResolveResult:
    """``minimax-oauth`` → AnthropicAuxiliaryClient over a callable bearer; (None, None) when absent.

    MiniMax OAuth resolves to an Anthropic-compatible inference endpoint with a callable
    bearer: tokens live ~15 minutes and the Anthropic SDK re-invokes the provider on each
    request, so a static string would 401 mid-session. ``is_oauth`` comes from
    ``anthropic_route_is_oauth`` — the MiniMax host is a third-party Anthropic-protocol
    endpoint, so the wrapper must NOT carry the native Claude Code OAuth identity (mcp__
    tool-name wire transforms, identity rewrites, response prefix stripping); those are
    api.anthropic.com-only (#114967).
    """
    from hermes_cli.auth_constants import AuthError

    from agent.auxiliary_client import (
        AnthropicAuxiliaryClient, _AuxProbeClientStub, _aux_probe_active,
        _get_aux_model_for_provider, _normalize_resolved_model, _route_client,
    )
    from agent.anthropic_credentials import anthropic_route_is_oauth
    from hermes_cli.auth import get_provider_auth_state, resolve_minimax_oauth_runtime_credentials

    # Probe mode answers "resolvable?" for availability gates and must not touch the
    # network: read the raw persisted state (access_token + inference_base_url present →
    # stub) and skip the refresh an expired token would otherwise trigger (mirrors
    # credential_pool.py::_seed_minimax_singleton).
    if _aux_probe_active():
        state = get_provider_auth_state("minimax-oauth")
        base_url = str((state or {}).get("inference_base_url") or "").strip().rstrip("/")
        if not ((state or {}).get("access_token") and base_url):
            _log_once_debug(_LOGGED_MINIMAX_ABSENT_KEYS, "minimax-oauth",
                            "resolve_provider_client: minimax-oauth not logged in")
            return None, None
        final_model = _normalize_resolved_model(
            req.model or _get_aux_model_for_provider(req.provider) or "MiniMax-M3", req.provider,
        )
        return _route_client(req, _AuxProbeClientStub(api_key="", base_url=base_url), final_model)

    try:
        credentials = resolve_minimax_oauth_runtime_credentials(as_token_provider=True)
    except AuthError as exc:
        # Expected absent/not-logged-in/quarantined states: the resolver contract is
        # "absent → (None, None), never an exception" (the aux ladder then falls through
        # to its Step-2 chain). Debug-once, like every other fall-through — a per-call
        # WARNING would recreate the #21521 log spam once a quarantine wipes the tokens.
        _log_once_debug(_LOGGED_MINIMAX_ABSENT_KEYS, "minimax-oauth",
                        "resolve_provider_client: minimax-oauth unavailable: %s", exc)
        return None, None
    except Exception as exc:
        # Deliberate boundary (BLE001): a genuinely unexpected failure still ends the arm
        # with (None, None) — never an exception into the aux ladder — but keeps the
        # traceback, logged once.
        if "minimax-oauth" not in _LOGGED_MINIMAX_UNEXPECTED_KEYS:
            _LOGGED_MINIMAX_UNEXPECTED_KEYS.add("minimax-oauth")
            logger.warning(
                "resolve_provider_client: unexpected minimax-oauth resolution failure: %s", exc,
                exc_info=True)
        return None, None
    token_provider = credentials.get("api_key")
    base_url = str(credentials.get("base_url") or "").strip().rstrip("/")
    if not callable(token_provider) or not base_url:
        _log_once_debug(_LOGGED_MINIMAX_ABSENT_KEYS, "minimax-oauth",
                        "resolve_provider_client: minimax-oauth credentials incomplete")
        return None, None
    final_model = _normalize_resolved_model(
        req.model or _get_aux_model_for_provider(req.provider) or "MiniMax-M3", req.provider,
    )
    from agent.anthropic_adapter import build_anthropic_client  # SDK-absent boundary, like _try_anthropic
    try:
        real_client = build_anthropic_client(token_provider, base_url)
    except ImportError:
        return None, None
    client = AnthropicAuxiliaryClient(
        real_client, final_model, token_provider, base_url,
        is_oauth=anthropic_route_is_oauth(base_url, token_provider))
    return _route_client(req, client, final_model)


def _resolve_plugin_oauth_arm(req: _ResolveRequest) -> _ResolveResult:
    from agent.auxiliary_plugin_oauth import resolve_plugin_oauth_client
    return resolve_plugin_oauth_client(req)


# ``api_key`` / ``external_process`` arms stay on the facade (they share its credential
# resolvers); the table maps the auth types whose arms are build-and-route one-liners
# or live here as topical arms.
REGISTRY_AUTHTYPE_ARMS: dict[str, Callable[[_ResolveRequest], _ResolveResult]] = {
    "vertex": _resolve_vertex_arm,
    "aws_sdk": _resolve_bedrock_arm,
    "oauth_minimax": _resolve_minimax_oauth_arm,
    # Plugin OAuth: nous / openai-codex / xai-oauth returned from their explicit branches.
    "oauth_device_code": _resolve_plugin_oauth_arm,
    "oauth_external": _resolve_plugin_oauth_arm,
}


def resolve_registry_client(req: _ResolveRequest) -> _ResolveResult:
    """PROVIDER_REGISTRY providers, dispatched on ``auth_type``; unknown providers log once."""
    from agent.auxiliary_client import (
        _LOGGED_UNKNOWN_PROVIDER_KEYS, _LOGGED_UNHANDLED_AUTHTYPE_KEYS,
        _resolve_api_key_branch, _resolve_external_process_branch,
    )

    provider = req.provider
    try:
        from hermes_cli.auth import (
            PROVIDER_REGISTRY, resolve_api_key_provider_credentials,
            resolve_external_process_provider_credentials,
        )
    except ImportError:
        logger.debug("hermes_cli.auth not available for provider %s", provider)
        return None, None
    pconfig = PROVIDER_REGISTRY.get(provider)
    if pconfig is None:
        _log_once_debug(_LOGGED_UNKNOWN_PROVIDER_KEYS, provider,
                        "resolve_provider_client: unknown provider %r", provider)
        return None, None
    auth_type = pconfig.auth_type
    if auth_type == "api_key":
        return _resolve_api_key_branch(req, pconfig, resolve_api_key_provider_credentials)
    if auth_type == "external_process":
        return _resolve_external_process_branch(req, resolve_external_process_provider_credentials(provider))
    arm = REGISTRY_AUTHTYPE_ARMS.get(auth_type)
    if arm is not None:
        return arm(req)
    # The first occurrence surfaces a real schema-drift bug; per-call retries stay silent.
    _log_once_debug(_LOGGED_UNHANDLED_AUTHTYPE_KEYS, (auth_type, provider),
                    "resolve_provider_client: unhandled auth_type %s for %s",
                    auth_type, provider)
    return None, None


def resolve_panel_go_client(req: _ResolveRequest) -> _ResolveResult | None:
    """Route Panel Go before named custom endpoints, using the Main resolver's profile slot."""
    from providers.opencode_go import PROVIDER, panel_go_turn_key
    if req.provider != PROVIDER:
        return None
    from hermes_cli.auth import AuthError
    from hermes_cli.runtime_provider import panel_go_runtime
    from agent import auxiliary_client as aux

    model = aux._normalize_resolved_model(req.model or aux._get_aux_model_for_provider(PROVIDER), PROVIDER)
    turn_key = panel_go_turn_key(aux._normalize_main_runtime(req.main_runtime))
    try:
        runtime = panel_go_runtime(PROVIDER, model, turn_api_key=turn_key)
    except AuthError:
        return None, None
    if runtime is None:
        return None
    key, url, mode = runtime["api_key"], runtime["base_url"], runtime["api_mode"]
    if aux._aux_probe_active():
        return aux._route_client(req, aux._AuxProbeClientStub(api_key=key, base_url=url), model)
    if mode == "anthropic_messages":
        from agent.anthropic_adapter import build_anthropic_client

        sdk = build_anthropic_client(key, url, panel_go=True)
        client = aux.AnthropicAuxiliaryClient(sdk, model, key, url, is_oauth=False)
    else:
        headers = aux._profile_default_headers(PROVIDER) or {}
        client = aux._create_openai_client(api_key=key, base_url=url, panel_go=True, default_headers=headers)
        if mode == "codex_responses" and not req.raw_codex:
            client = aux.CodexAuxiliaryClient(client, model)
    routed, final_model = aux._route_client(req, client, model)
    routed._hermes_panel_go = True
    return routed, final_model


def resolve_aux_verify(base_url: str | None, *, panel_go: bool = False) -> Any:
    """httpx ``verify`` for an aux base_url, mirroring the main client (per-provider ``ssl_ca_cert`` /
    ``ssl_verify``; otherwise the OS trust store); any failure → httpx default (``True``)."""
    try:
        from agent.ssl_verify import resolve_httpx_verify
        from hermes_cli.config import get_custom_provider_tls_settings, load_config_readonly
        from providers.opencode_go import is_panel_go_endpoint
        tls = {} if panel_go or is_panel_go_endpoint(base_url) else get_custom_provider_tls_settings(
            str(base_url or ""), config=load_config_readonly())
        return resolve_httpx_verify(
            ca_bundle=tls.get("ssl_ca_cert"), ssl_verify=tls.get("ssl_verify"), base_url=str(base_url or ""))
    except Exception:  # health: allow BLE001 -- a broken settings lookup keeps TLS verification on without logging config
        return True
