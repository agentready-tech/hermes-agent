"""AgentSee proxy plan-limit 429s (AGE-40): no retry, no backoff, no key bench; straight to the
employee's own fallback, else the proxy's sentence verbatim in chat."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
from openai import OpenAI

from agent.error_classifier import FailoverReason, classify_api_error
from agent.turn_failure_copy import FAILED_TURN_NOTICE, PARTIAL_FAILED_TURN_NOTICE
from run_agent import AIAgent

PROXY_URL = "https://panel.example/app/api/agents/env_1/inference/v1"
MESSAGE = (
    "Лимит тарифа на 5 часов исчерпан. Обновится в 14:00 UTC 08.12. "
    "Чтобы не ждать, подключите свою подписку в настройках сотрудника."
)


def _proxy_429(code: str, message: str = MESSAGE, window: str = "5h") -> Exception:
    """The exception the OpenAI SDK raises for the proxy's response (spec §5.4)."""
    body = {"error": {"type": code, "message": message, "request_id": "req_1",
                      "resetsAt": "2026-12-08T14:00:00Z", "window": window}}
    request = httpx.Request("POST", f"{PROXY_URL}/chat/completions")
    response = httpx.Response(429, json=body, headers={"retry-after": "7200"}, request=request)
    return OpenAI(api_key="k", base_url=PROXY_URL)._make_status_error_from_response(response)


@pytest.mark.parametrize("code, window", [("fair_use_limit_exceeded", "5h"),
                                          ("fair_use_limit_exceeded", "month"),
                                          ("fallback_budget_exceeded", "month")])
def test_plan_limit_codes_fall_back_without_retry_or_rotation(code, window):
    verdict = classify_api_error(_proxy_429(code, window=window), provider="custom")
    assert verdict.reason is FailoverReason.plan_limit
    assert (verdict.retryable, verdict.should_fallback, verdict.should_rotate_credential) == (False, True, False)
    assert verdict.message == MESSAGE


def test_plan_limit_code_in_the_wrapped_body_shape():
    """Clients that keep the whole response body (``{"error": {...}}``) classify the same."""
    class _Err(Exception):
        status_code = 429
        response = None
        body = {"error": {"type": "fallback_budget_exceeded", "message": MESSAGE, "window": "month"}}

    verdict = classify_api_error(_Err("Error code: 429"), provider="custom")
    assert verdict.reason is FailoverReason.plan_limit and verdict.message == MESSAGE


def test_other_429_keeps_rate_limit_backoff_and_rotation():
    request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    response = httpx.Response(429, json={"error": {"type": "rate_limit_exceeded", "message": "Rate limit exceeded"}},
                              headers={"retry-after": "20"}, request=request)
    err = OpenAI(api_key="k")._make_status_error_from_response(response)
    verdict = classify_api_error(err, provider="openai")
    assert verdict.reason is FailoverReason.rate_limit
    assert (verdict.retryable, verdict.should_fallback, verdict.should_rotate_credential) == (True, True, True)


def _agent(fallback_model=None) -> AIAgent:
    with (
        patch("model_tools.get_tool_definitions", return_value=[]),
        patch("model_tools.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI", return_value=MagicMock()),
    ):
        agent = AIAgent(api_key="employee-gateway-key", base_url=PROXY_URL, provider="custom", model="glm-5",
                        quiet_mode=True, skip_context_files=True, skip_memory=True, fallback_model=fallback_model)
    agent.client = MagicMock()
    agent._credential_pool = MagicMock(provider="custom")
    return agent


def _run(agent: AIAgent, fake_call):
    pool = agent._credential_pool
    fb_client = MagicMock(api_key="own-key", base_url="https://openrouter.ai/api/v1",
                          _custom_headers=None, default_headers=None)
    with (
        patch.object(agent, "_interruptible_api_call", side_effect=fake_call),
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
        patch("agent.process_bootstrap.OpenAI", return_value=MagicMock()),
        patch("agent.auxiliary_client.resolve_provider_client", return_value=(fb_client, "own-model")),
        patch("hermes_cli.model_normalize.normalize_model_for_provider", side_effect=lambda m, p: m),
        patch("agent.model_metadata.get_model_context_length", return_value=200000),
        patch("agent.turn_api_error.interruptible_backoff_sleep") as backoff,
    ):
        result = agent.run_conversation("hello")
    backoff.assert_not_called()
    pool.mark_exhausted_and_rotate.assert_not_called()
    return result


def test_plan_limit_switches_to_the_employee_fallback_on_the_first_429():
    agent = _agent([{"provider": "openrouter", "model": "own-model", "base_url": "https://openrouter.ai/api/v1"}])
    calls = []

    def fake_call(api_kwargs):
        calls.append(agent.provider)
        if len(calls) == 1:
            raise _proxy_429("fair_use_limit_exceeded")
        msg = SimpleNamespace(content="answered by own provider", tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="stop")], model="own-model", usage=None)

    result = _run(agent, fake_call)
    assert calls == ["custom", "openrouter"]
    assert result["final_response"] == "answered by own provider"
    # No primary cooldown armed: the plan-limit reason is outside the rate-limit cooldown family.
    assert getattr(agent, "_rate_limit_backoff_count", 0) == 0


@pytest.mark.parametrize("code", ["fair_use_limit_exceeded", "fallback_budget_exceeded"])
def test_plan_limit_without_fallback_ends_the_turn_with_the_proxy_text(code):
    agent = _agent()
    calls = []

    def fake_call(api_kwargs):
        calls.append(agent.provider)
        raise _proxy_429(code)

    result = _run(agent, fake_call)
    assert calls == ["custom"]
    assert result["failed"] is True and result["failure_reason"] == "plan_limit"
    # Panel shows ``error``, Telegram and the TUI ``final_response``: both carry the sentence whole.
    assert result["final_response"] == MESSAGE
    assert result["error"] == MESSAGE
    assert PARTIAL_FAILED_TURN_NOTICE not in result["final_response"]


def test_plan_limit_after_a_tool_call_keeps_the_side_effect_warning():
    """A tool already ran this turn: the proxy's sentence is followed by the usual "verify their
    effects" warning, in ``final_response`` (Telegram) and ``error`` (Panel, history boundary)."""
    agent = _agent()
    calls = []

    def fake_call(api_kwargs):
        calls.append(agent.provider)
        if len(calls) == 1:
            call = SimpleNamespace(id="call_1", type="function",
                                   function=SimpleNamespace(name="todo", arguments="{}"))
            msg = SimpleNamespace(content="", tool_calls=[call])
            return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="tool_calls")],
                                   model="glm-5", usage=None)
        raise _proxy_429("fair_use_limit_exceeded")

    result = _run(agent, fake_call)
    expected = f"{MESSAGE}\n\n{PARTIAL_FAILED_TURN_NOTICE}"
    assert result["failure_reason"] == "plan_limit"
    assert result["final_response"] == expected and result["error"] == expected


def test_telegram_delivers_the_proxy_text_unchanged():
    """The chat sanitizer swaps provider-error envelopes (``HTTP 429: …``) for generic copy; the bare
    sentence is not one."""
    from gateway.run import _sanitize_gateway_final_response

    assert _sanitize_gateway_final_response("telegram", MESSAGE) == MESSAGE


@pytest.mark.parametrize("reason, error, boundary", [
    ("plan_limit", MESSAGE, MESSAGE),
    # The warning is already in ``error`` (``_plan_limit_result``): the boundary must not repeat it.
    ("plan_limit", f"{MESSAGE}\n\n{PARTIAL_FAILED_TURN_NOTICE}", f"{MESSAGE}\n\n{PARTIAL_FAILED_TURN_NOTICE}"),
    ("format_error", "HTTP 400: bad", FAILED_TURN_NOTICE),
])
def test_durable_failed_turn_boundary(reason, error, boundary):
    """Panel rereads history and shows the closing row as the employee's reply: under a plan limit it
    is the proxy's sentence, every other failure keeps the generic notice."""
    from agent.conversation_loop import _close_durable_failed_turn

    db = MagicMock()
    db.latest_conversation_role.return_value = "user"
    agent = SimpleNamespace(_session_db=db, session_id="sess-1", _persist_disabled=False, provider="custom",
                            model="glm-5", _flush_messages_to_session_db=MagicMock())
    messages = [{"role": "user", "content": "hello"}]
    _close_durable_failed_turn(agent, {"failed": True, "completed": False, "failure_reason": reason,
                                       "error": error,
                                       "messages": messages})
    assert messages[-1]["role"] == "assistant" and messages[-1]["content"] == boundary
    agent._flush_messages_to_session_db.assert_called_once_with(messages)
