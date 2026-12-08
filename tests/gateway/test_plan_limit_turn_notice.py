"""A plan-limit failure reaches chat as the AgentSee proxy's sentence alone (AGE-40): the generic
"send it again" notice would contradict its reset time. Other failures keep the notice."""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import gateway.run as gateway_run
from agent.turn_failure_copy import FAILED_TURN_NOTICE, PARTIAL_FAILED_TURN_NOTICE
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageEvent
from gateway.session import SessionEntry, SessionSource, build_session_key

MESSAGE = (
    "Лимит тарифа на 5 часов исчерпан. Обновится в 14:00 UTC 08.12. "
    "Чтобы не ждать, подключите свою подписку в настройках сотрудника."
)


class CaptureAdapter(BasePlatformAdapter):
    def __init__(self):
        super().__init__(PlatformConfig(enabled=True, token="fake-token"), Platform.TELEGRAM)
        self.sent = []

    async def connect(self) -> bool:
        return True

    async def disconnect(self) -> None:
        return None

    async def send(self, chat_id, content, reply_to=None, metadata=None) -> SendResult:
        self.sent.append(content)
        return SendResult(success=True, message_id="tg-1")

    async def send_typing(self, chat_id, metadata=None) -> None:
        return None

    async def get_chat_info(self, chat_id):
        return {"id": chat_id}


def _runner(adapter, result) -> gateway_run.GatewayRunner:
    runner = object.__new__(gateway_run.GatewayRunner)
    runner.config = GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="fake-token")})
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner._voice_mode = {}
    runner.hooks = SimpleNamespace(emit=AsyncMock(), loaded_hooks=False)
    store = runner.session_store = MagicMock()
    store.get_or_create_session.return_value = SessionEntry(
        session_key="agent:main:telegram:dm:42", session_id="sess-1", created_at=datetime.now(),
        updated_at=datetime.now(), platform=Platform.TELEGRAM, chat_type="dm",
    )
    store.load_transcript.return_value = []
    store.has_any_sessions.return_value = True
    store.has_platform_message_id = MagicMock(return_value=False)
    store.transcript_tail_role = MagicMock(return_value="user")
    runner._running_agents, runner._pending_messages, runner._pending_approvals = {}, {}, {}
    runner._session_db = None
    runner._is_user_authorized = lambda _source: True
    runner._set_session_env = lambda _context: None
    runner._run_agent = AsyncMock(return_value=result)
    return runner


def _failed(text: str, reason: str, messages=None) -> dict:
    return {"final_response": text, "error": text, "failed": True, "completed": False, "failure_reason": reason,
            "failure_retryable": False, "messages": messages or [{"role": "user", "content": "hello"}], "tools": [],
            "history_offset": 0, "api_calls": 1, "last_prompt_tokens": 0}


async def _deliver(monkeypatch, tmp_path, result) -> list:
    adapter = CaptureAdapter()
    runner = _runner(adapter, result)
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "fake"})
    monkeypatch.setattr("agent.model_metadata.get_model_context_length", lambda *_a, **_k: 100_000)
    monkeypatch.setenv("TELEGRAM_HOME_CHANNEL", "42")
    adapter.set_message_handler(runner._handle_message)
    event = MessageEvent(text="hello", message_id="m-1", source=SessionSource(
        platform=Platform.TELEGRAM, chat_id="42", chat_type="dm", user_id="42"))
    await adapter._process_message_background(event, build_session_key(event.source))
    return adapter.sent, runner.session_store.append_to_transcript.call_args_list[-1].args[1]


@pytest.mark.asyncio
async def test_plan_limit_reply_is_the_proxy_sentence_alone(monkeypatch, tmp_path):
    sent, boundary = await _deliver(monkeypatch, tmp_path, _failed(MESSAGE, "plan_limit"))
    assert sent == [MESSAGE]
    # The row closing the turn in history (Panel replays it) carries the same sentence.
    assert boundary["role"] == "assistant" and boundary["content"] == MESSAGE


@pytest.mark.asyncio
async def test_other_failures_keep_the_resend_notice(monkeypatch, tmp_path):
    sent, boundary = await _deliver(monkeypatch, tmp_path, _failed("The model provider rejected the request.", "format_error"))
    assert len(sent) == 1 and sent[0].endswith(FAILED_TURN_NOTICE)
    assert boundary["role"] == "assistant" and boundary["content"] == FAILED_TURN_NOTICE


@pytest.mark.asyncio
async def test_plan_limit_after_a_tool_keeps_one_side_effect_warning(monkeypatch, tmp_path):
    """The agent already appended the warning; the gateway adds no second notice in chat or history."""
    text = f"{MESSAGE}\n\n{PARTIAL_FAILED_TURN_NOTICE}"
    messages = [{"role": "user", "content": "hello"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function",
                                                                     "function": {"name": "todo", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c1", "content": "ok"}]
    sent, boundary = await _deliver(monkeypatch, tmp_path, _failed(text, "plan_limit", messages))
    assert sent == [text]
    assert boundary["content"] == text
