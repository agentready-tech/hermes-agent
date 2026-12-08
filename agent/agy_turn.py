"""Guard the existing native dispatch, never execute from the provider adapter."""

from contextlib import contextmanager
from contextvars import ContextVar
from threading import Event, Lock
from typing import Any

from agent.message_sanitization import coalesce_tool_call_id
from hermes_constants import get_hermes_home
from providers.agy_policy import AgyError, PROVIDER, is_agy


class AcpScope:
    """The request thread shares this handle with its owning conversation turn."""

    def __init__(self):
        self.lock = Lock()
        self.cancelled = Event()
        self.session = None

    def close_if_idle(self):
        if not self.lock.acquire(blocking=False):
            return
        try:
            if self.session is not None:
                session, self.session = self.session, None
                session.close()
        finally:
            self.lock.release()


acp_scope: ContextVar[AcpScope | None] = ContextVar("agy_acp_scope", default=None)


@contextmanager
def acp_turn_scope():
    scope = AcpScope()
    token = acp_scope.set(scope)
    try:
        yield
    finally:
        acp_scope.reset(token)
        scope.cancelled.set()
        scope.close_if_idle()


_compaction_route: ContextVar[tuple[Any, str] | None] = ContextVar("agy_compaction_route", default=None)


@contextmanager
def compaction_client_scope(agent):
    if not is_agy(getattr(agent, "provider", None)):
        yield
        return
    token = _compaction_route.set((agent.client, agent.model))
    try:
        yield
    finally:
        _compaction_route.reset(token)


def summarize_for_compaction(model: str, messages: list, route_info: dict[str, str] | None):
    from agent.auxiliary_client import (
        _aux_interrupt_cancel_requested,
        _notify_aux_dispatch,
        _notify_aux_provider_response,
        _relay_sync_completion,
        _validate_llm_response,
    )

    route = _compaction_route.get()
    if route is None or route[1] != model or route[0].home != get_hermes_home():
        raise AgyError("unavailable")
    client, _ = route
    if route_info is not None:
        route_info.update(provider=PROVIDER, model=model)

    def complete(request):
        # A live chat ACP session may still be awaiting a tool result.
        with acp_turn_scope():
            request_client = client.for_request(cancelled=_aux_interrupt_cancel_requested)
            _notify_aux_dispatch()
            result = request_client.create(model=model, messages=request["messages"])
            _notify_aux_provider_response()
            return result

    response = _relay_sync_completion(
        client, {"model": model, "messages": messages}, provider=PROVIDER,
        api_mode="chat_completions", create=complete,
    )
    return _validate_llm_response(response, "compression", provider=PROVIDER)


def auxiliary_route(task, provider, model, base_url, api_key, main_runtime) -> tuple[str | None] | None:
    """``(model,)`` when an auxiliary task's route is Gemini Antigravity, else None.

    Gemini owns the task when its route names it, or when an inherited route ("auto"/"main") lands on a
    Gemini main runtime. The task's own model (call or ``auxiliary.<task>.model``) wins; without one it is
    ``None`` (the live catalog's lightest). Never another provider. Compression is not routed here: its
    summary stays on the chat model through ``summarize_for_compaction``.
    """
    from agent.auxiliary_client import _normalize_main_runtime, _read_main_provider, _resolve_task_provider_model

    if task == "compression":
        return None
    if is_agy(provider):  # before resolution, which turns provider + agy:// base_url into "custom"
        return (None if not model or model.lower() == "auto" else model,)
    route_provider, route_model, *_ = _resolve_task_provider_model(task, provider, model, base_url, api_key)
    if is_agy(route_provider):
        return (route_model,)
    if str(route_provider or "").strip().lower() in {"auto", "main"}:
        if is_agy(_normalize_main_runtime(main_runtime).get("provider") or _read_main_provider()):
            return (route_model,)
    return None


def auxiliary_completion(task: str | None, model: str | None, messages: list, tools: list | None, stream: bool,
                         route_info: dict[str, str] | None, timeout: float | None, cancelled=lambda: False):
    """Every routed auxiliary task: the task's model, else the live catalog's lightest.

    A fresh client and ACP scope per call, so a parent turn's open session (awaiting a tool result)
    is never touched; the credential slot is shared (AGE-17). ``timeout`` (the call's, else the task's
    configured one) bounds the request. Refusals surface as ``AgyError``.
    """
    from agent.auxiliary_client import (
        _aux_interrupt_cancel_requested,
        _effective_aux_timeout,
        _notify_aux_dispatch,
        _notify_aux_provider_response,
        _relay_sync_completion,
        _validate_llm_response,
    )
    from hermes_runtime.standalone.agy_runtime import profile_for

    profile = profile_for(get_hermes_home())
    model = model or profile.catalog().lightest()
    if route_info is not None:
        route_info.update(provider=PROVIDER, model=model)
    client = profile.create_client(cancelled=lambda: cancelled() or _aux_interrupt_cancel_requested())
    timeout = _effective_aux_timeout(task, timeout)

    def complete(request):
        with acp_turn_scope():
            _notify_aux_dispatch()
            result = client.create(model=model, messages=request["messages"], tools=tools, stream=stream,
                                   timeout_s=timeout)
            _notify_aux_provider_response()
            return result

    if stream:
        return complete({"messages": messages})
    response = _relay_sync_completion(
        client, {"model": model, "messages": messages}, provider=PROVIDER,
        api_mode="chat_completions", create=complete,
    )
    return _validate_llm_response(response, task, provider=PROVIDER)


async def auxiliary_completion_async(task, model, messages, tools, route_info, timeout):
    """Run on a worker thread; cancelling the awaiting task stops the ACP request too."""
    import asyncio

    cancelled = Event()
    try:
        return await asyncio.to_thread(auxiliary_completion, task, model, messages, tools, False, route_info,
                                       timeout, cancelled.is_set)
    except asyncio.CancelledError:
        cancelled.set()
        raise


def _history_ids(rows):
    for row in rows:
        if row.get("role") == "assistant":
            yield from (coalesce_tool_call_id(call) for call in row.get("tool_calls") or ())
        elif row.get("role") == "tool":
            yield row.get("tool_call_id")


def reject_proposal(agent, calls, messages):
    if agent._interrupt_requested:
        return AgyError("cancelled")
    if len(calls) != 1 or calls[0].function.name not in agent.valid_tool_names:
        return AgyError("protocol")
    call_id = coalesce_tool_call_id(calls[0])
    if not call_id or call_id != calls[0].id:
        return AgyError("protocol")
    admitted = agent._agy_admitted_call_ids
    if call_id in admitted or call_id in _history_ids(messages):
        return AgyError("duplicate_tool_call")
    db = agent._session_db
    if db is not None:
        rows = db.get_messages_as_conversation(agent.session_id, include_ancestors=True, include_compacted=True)
        if call_id in _history_ids(rows):
            return AgyError("duplicate_tool_call")
    admitted.add(call_id)
    return None


def initialize(agent, base_url):
    from providers.agy_policy import LOCAL_ENDPOINT, PROVIDER, is_agy
    if not is_agy(agent.provider):
        return False
    if agent.provider != PROVIDER or (base_url and base_url != LOCAL_ENDPOINT):
        raise AgyError("unavailable")
    agent.api_mode, agent.base_url, agent.api_key = "chat_completions", LOCAL_ENDPOINT, "local-process"
    agent._client_kwargs = {"base_url": LOCAL_ENDPOINT, "api_key": agent.api_key}
    agent.client = agent._create_openai_client(agent._client_kwargs, reason="agent_init", shared=True)
    return True


def supplied_client(agent):
    from hermes_constants import get_hermes_home
    from hermes_runtime.standalone.agy_runtime import profile_for
    from providers.agy_policy import PROVIDER, is_agy
    provider = getattr(agent, "provider", None)
    if not is_agy(provider):
        return None
    if provider != PROVIDER:
        raise AgyError("unavailable")
    return profile_for(get_hermes_home()).create_client(cancelled=lambda: bool(agent._interrupt_requested))


def reject_in_round(agent, calls, messages, guarded):
    return reject_proposal(agent, calls, messages) if guarded else None


def refused_flush(outcome, guarded):
    return outcome is not True if guarded else outcome is False


def require_current_tool_authority(agent):
    from providers.agy_policy import is_agy
    if not is_agy(getattr(agent, "provider", None)):
        return
    if agent._interrupt_requested:
        raise AgyError("cancelled")
    agent.client.require_current()
