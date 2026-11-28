"""Skipped managed calls cannot end a turn on an imaginary completion event."""

import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
import pytest
from openai.types.chat import ChatCompletion


@pytest.fixture
def managed_agent(monkeypatch):
    from hermes_runtime.adapters import hermes
    from hermes_runtime.adapters.state import ensure_home_session
    from hermes_state import SessionDB
    from run_agent import AIAgent

    with tempfile.TemporaryDirectory(prefix="hstop-") as directory:
        home = Path(directory)
        monkeypatch.setenv("HERMES_HOME", directory)
        monkeypatch.setattr("hermes_state.DEFAULT_DB_PATH", home / "state.db")
        monkeypatch.setattr(hermes, "_home", home.resolve())
        ensure_home_session()
        db = SessionDB()
        with patch("agent.process_bootstrap.OpenAI"):
            agent = AIAgent(api_key="test-only", base_url="http://127.0.0.1:9/v1", provider="custom",
                model="test/model", quiet_mode=True, session_db=db, session_id="agentready_home",
                skip_context_files=True, skip_memory=True, enabled_toolsets=["web"])
        agent.compression_enabled, agent.save_trajectories, agent.tool_delay = False, False, 0
        yield agent, db, home
        db.close()
        from hermes_logging import _reset_queued_handlers
        _reset_queued_handlers()


def reply(text=None, *, call_id=None):
    message = {"role": "assistant", "content": text}
    if call_id:
        message["tool_calls"] = [{"id": call_id, "type": "function", "function": {
            "name": "web_search", "arguments": '{"query":"requested work"}'}}]
    return ChatCompletion(id="test-reply", object="chat.completion", created=1, model="test/model",
        choices=[{"index": 0, "message": message, "finish_reason": "tool_calls" if call_id else "stop"}],
        usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15})


@pytest.mark.parametrize(("judge", "with_tool", "managed"), [
    pytest.param("openrouter_decisions", False, True, id="legacy-dialogue"),
    pytest.param("openrouter_decisions", True, True, id="legacy-one-shot-tool"),
    pytest.param("openrouter_decisions", False, False, id="ordinary-cli"),
    pytest.param("goal_judge", False, False, id="legacy-auxiliary-judge"),
    pytest.param(None, False, True, id="new-dialogue"),
])
def test_turn_ignores_removed_continuation_guard(managed_agent, monkeypatch, judge, with_tool, managed):
    from hermes_cli.config import atomic_config_write, load_config
    from hermes_runtime.adapters import hermes

    agent, db, home = managed_agent
    if not managed:
        monkeypatch.setattr(hermes, "_home", None)
        agent.session_id = "ordinary-cli"
        agent.platform = "cli"
        db.create_session(agent.session_id, source="cli")

    config = {"auxiliary": {"title_generation": {"enabled": False}}}
    if judge:
        config["agent"] = {"continuation_guard": {
            "enabled": True, "judge": judge, "model": "fixture/decisions",
        }}
    config_path = home / "config.yaml"
    atomic_config_write(config_path, config)
    saved_config = config_path.read_bytes()
    monkeypatch.setenv("OPENROUTER_API_KEY", "fixture-only")
    decisions = Mock(return_value=httpx.Response(
        200, request=httpx.Request("POST", "https://fixture.invalid/api/alpha/decisions"),
        json={"answers": {"verdict": {"type": "choice", "choice": "stop"}}},
    ))
    auxiliary = Mock(return_value=reply('{"verdict":"stop"}'))
    monkeypatch.setattr(httpx.Client, "post", decisions)
    monkeypatch.setattr("agent.auxiliary_client.call_llm", auxiliary)

    final = "The requested check is complete." if with_tool else "Hello."
    replies = [reply(call_id="read"), reply(final)] if with_tool else [reply(final)]
    model = Mock(side_effect=replies)
    tool = Mock(return_value='{"result":"checked"}')
    monkeypatch.setattr(agent, "_interruptible_api_call", model)
    monkeypatch.setattr(agent, "_interruptible_streaming_api_call", model)
    monkeypatch.setattr("model_tools.handle_function_call", tool)

    result = agent.run_conversation("Check the current status." if with_tool else "Hello.")

    assert result["completed"] and result["final_response"] == final
    assert db.get_messages_as_conversation(agent.session_id)[-1]["content"] == final
    assert model.call_count == len(replies)
    assert tool.call_count == int(with_tool)
    assert (auxiliary.call_count, decisions.call_count) == (0, 0)
    assert config_path.read_bytes() == saved_config
    if not judge:
        assert "continuation_guard" not in load_config()["agent"]


def test_incoming_before_dispatch_rechecks_unstarted_work_without_a_wakeup(managed_agent, monkeypatch):
    from hermes_runtime.adapters.turns import forward_to_active_turn

    agent, db, _ = managed_agent
    requests, executed = [], []

    def model(payload, *args, **kwargs):
        requests.append(payload["messages"])
        if len(requests) == 1:
            assert forward_to_active_turn("Give a status update and continue the requested work.")
            return reply(call_id="skipped")
        if len(requests) == 2:
            return reply("I am doing it; I will report later.")
        if len(requests) == 3:
            return reply(call_id="retry")
        return reply("The requested work is complete.")

    def handler(name, args, *a, **kw):
        executed.append(name)
        return '{"result":"requested work completed"}'

    monkeypatch.setattr(agent, "_interruptible_api_call", model)
    monkeypatch.setattr(agent, "_interruptible_streaming_api_call", model)
    monkeypatch.setattr("model_tools.handle_function_call", handler)

    result = agent.run_conversation("Do the requested work.")

    assert result["final_response"] == "The requested work is complete."
    assert executed == ["web_search"]  # the skipped call never executed; retry executes once
    rows = db.get_messages_as_conversation(agent.session_id)
    skipped = next(r for r in rows if r.get("tool_call_id") == "skipped" and r["role"] == "tool")
    assert "completion event" not in skipped["content"].lower()
    assert '"reason": "incoming_event"' in skipped["content"]
    assert any(r.get("finish_reason") == "continuation_required" for r in rows)
    assert all(not r.get("_verification_stop_synthetic") for r in result["messages"])


@pytest.mark.parametrize("budget,expected_calls", [(None, 3), (2, 2)])
def test_native_recheck_is_bounded_without_leaking_diagnostics(managed_agent, monkeypatch, budget, expected_calls):
    from hermes_runtime.adapters.turns import forward_to_active_turn

    agent, db, _ = managed_agent
    if budget is not None:
        agent.max_iterations = agent.iteration_budget.max_total = budget
    requests = []

    def model(payload, *args, **kwargs):
        requests.append(payload)
        if len(requests) == 1:
            assert forward_to_active_turn("Continue and report status.")
            return reply(call_id="skipped")
        return reply("I will report later.")

    monkeypatch.setattr(agent, "_interruptible_api_call", model)
    monkeypatch.setattr(agent, "_interruptible_streaming_api_call", model)
    handler = Mock(side_effect=AssertionError("A skipped call must not execute"))
    monkeypatch.setattr("model_tools.handle_function_call", handler)

    result = agent.run_conversation("Do the requested work.")

    assert len(requests) == expected_calls
    assert result["final_response"] == "I will report later."
    assert db.get_messages_as_conversation(agent.session_id)[-1]["content"] == result["final_response"]
    handler.assert_not_called()
