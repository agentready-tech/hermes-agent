"""``X-AgentSee-Session-Id`` on every request to the managed inference address (AGE-16 §4 п.5, §5.1).

The main chat sends ``main:<conversation>``, each subagent its own ``subagent:<subagent_id>`` (also
after resume and compaction), and a call without any session context ``oneshot:<uuid>``.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent import auxiliary_client as aux
from agent import portal_tags
from run_agent import AIAgent

PROXY = "https://panel.invalid/app/api/agents/env_fixture/inference/v1"
HEADER = "X-AgentSee-Session-Id"
_MSGS = [{"role": "user", "content": "hi"}]


@pytest.fixture
def managed_home(tmp_path, monkeypatch):
    home = tmp_path / "employee"
    home.mkdir()
    (home / "config.yaml").write_text(json.dumps({"autonomous": {"panel": {
        "url": "https://panel.invalid", "environment_id": "env_fixture"}}}))
    monkeypatch.setenv("HERMES_HOME", str(home))
    # A generic affinity header declared for the same URL must not leak the shared conversation root.
    entry = {"name": "agentsee", "provider_key": "agentsee", "base_url": PROXY, "session_affinity_header": HEADER}
    with patch("hermes_cli.config.get_compatible_custom_providers", return_value=[entry]):
        yield home


@pytest.fixture
def out_of_turn():
    tokens = (aux._RUNTIME_MAIN_CONTEXT.set(None), portal_tags.set_conversation_context(None),
              portal_tags.set_affinity_scope(None), portal_tags.set_subagent_scope(None))
    try:
        yield
    finally:
        aux._RUNTIME_MAIN_CONTEXT.reset(tokens[0])
        portal_tags.reset_conversation_context(tokens[1])
        portal_tags.reset_affinity_scope(tokens[2])
        portal_tags.reset_subagent_scope(tokens[3])


def _agent(session_id, base_url=PROXY, subagent_id=None):
    with (patch("model_tools.get_tool_definitions", return_value=[]),
          patch("model_tools.check_toolset_requirements", return_value={}),
          patch("agent.process_bootstrap.OpenAI")):
        agent = AIAgent(api_key="fixture-employee-key", base_url=base_url, provider="custom",
                        model="deepseek-v4.1-flash", api_mode="chat_completions", quiet_mode=True,
                        skip_context_files=True, skip_memory=True, session_id=session_id)
    if subagent_id:
        agent._subagent_id = subagent_id
    agent.client = MagicMock()
    message = SimpleNamespace(content="done", tool_calls=None)
    agent.client.chat.completions.create.return_value = SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason="stop")], model="deepseek-v4.1-flash",
        usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2))
    return agent


def _sent(agent, prompt="hello"):
    agent.run_conversation(prompt)
    return [(call.kwargs.get("extra_headers") or {}).get(HEADER)
            for call in agent.client.chat.completions.create.call_args_list]


def test_main_chat_and_subagents_send_distinct_stable_branch_ids(managed_home, out_of_turn):
    parent = _agent("root-session")
    assert set(_sent(parent)) == {"main:root-session"}
    assert set(_sent(parent, "after tool")) == {"main:root-session"}

    # A child shares the parent's conversation root but owns its branch.
    child = _agent("child-session", subagent_id="project-0123abcd")
    child._parent_session_id = "root-session"
    assert set(_sent(child)) == {"subagent:project-0123abcd"}

    # A resumed persistent subagent is a new AIAgent with the same subagent_id.
    resumed = _agent("child-session-2", subagent_id="project-0123abcd")
    resumed._parent_session_id = "root-session"
    assert set(_sent(resumed)) == {"subagent:project-0123abcd"}

    sibling = _agent("sibling-session", subagent_id="sa-1-feedc0de")
    sibling._parent_session_id = "root-session"
    assert set(_sent(sibling)) == {"subagent:sa-1-feedc0de"}
    # The turn scope never leaks out to the caller.
    assert portal_tags.get_subagent_scope() is None


def test_out_of_turn_compaction_keeps_the_subagent_branch(managed_home, out_of_turn):
    child = _agent("child-session", subagent_id="project-0123abcd")
    seen = []

    def fake_compress(agent, messages, system_message, **_kwargs):
        from agent.opencode_affinity import merge_session_affinity_headers

        seen.append(merge_session_affinity_headers({}, "custom", PROXY, None)["extra_headers"][HEADER])
        return messages, system_message

    with patch("agent.conversation_compression.compress_context", fake_compress):
        from agent.conversation_compression import CompressionCommitFence

        child._agentready_native_compress_context(list(_MSGS), "system", force=True,
                                                  commit_fence=CompressionCommitFence())
    assert seen == ["subagent:project-0123abcd"]
    assert portal_tags.get_subagent_scope() is None


def test_compaction_from_an_inherited_foreign_context_keeps_its_own_branch(managed_home, out_of_turn):
    """A thread carrying the parent's (or a sibling's) ambient scope must not lend it to this summary."""
    seen = []

    def fake_compress(agent, messages, system_message, **_kwargs):
        from agent.opencode_affinity import merge_session_affinity_headers

        seen.append(merge_session_affinity_headers({}, "custom", PROXY, None)["extra_headers"][HEADER])
        return messages, system_message

    from agent.conversation_compression import CompressionCommitFence

    child = _agent("child-session", subagent_id="project-0123abcd")
    parent = _agent("root-session")
    conversation = portal_tags.set_conversation_context("root-session")
    try:
        with patch("agent.conversation_compression.compress_context", fake_compress):
            for ambient in (None, "sa-9-0ther0ne"):
                scope = portal_tags.set_subagent_scope(ambient)
                try:
                    child._agentready_native_compress_context(list(_MSGS), "system", force=True,
                                                              commit_fence=CompressionCommitFence())
                    parent._agentready_native_compress_context(list(_MSGS), "system", force=True,
                                                               commit_fence=CompressionCommitFence())
                    assert portal_tags.get_subagent_scope() == ambient
                finally:
                    portal_tags.reset_subagent_scope(scope)
    finally:
        portal_tags.reset_conversation_context(conversation)
    assert seen == ["subagent:project-0123abcd", "main:root-session"] * 2


def test_auxiliary_calls_follow_the_branch_and_stateless_calls_are_oneshot(managed_home, out_of_turn):
    def aux_header():
        return aux._build_call_kwargs("custom", "deepseek-v4.1-flash", _MSGS, base_url=PROXY)["extra_headers"][HEADER]

    first, second = aux_header(), aux_header()
    for value in (first, second):
        prefix, _, raw = value.partition(":")
        assert prefix == "oneshot" and str(uuid.UUID(raw)) == raw
    assert first != second

    token = aux.set_runtime_main("custom", "deepseek-v4.1-flash", base_url=PROXY, session_id="root-session")
    try:
        assert aux_header() == "main:root-session"
        scope = portal_tags.set_subagent_scope("sa-2-0badf00d")
        try:
            assert aux_header() == "subagent:sa-2-0badf00d"
        finally:
            portal_tags.reset_subagent_scope(scope)
    finally:
        aux._RUNTIME_MAIN_CONTEXT.reset(token)


def test_header_is_only_sent_to_the_profiles_managed_address(managed_home, out_of_turn):
    from agent.opencode_affinity import merge_session_affinity_headers

    for url in ("https://attacker.invalid/v1", "https://panel.invalid/app/api/agents/another/inference/v1",
                "https://other-panel.invalid/app/api/agents/env_fixture/inference/v1"):
        assert HEADER not in (merge_session_affinity_headers({}, "custom", url, "root-session").get("extra_headers") or {})
    pinned = merge_session_affinity_headers({"extra_headers": {HEADER: "main:pinned"}}, "custom", PROXY, "root-session")
    assert pinned["extra_headers"] == {HEADER: "main:pinned"}


def test_profile_without_panel_binding_sends_no_managed_header(tmp_path, monkeypatch, out_of_turn):
    from agent.opencode_affinity import merge_session_affinity_headers

    home = tmp_path / "employee"
    home.mkdir()
    (home / "config.yaml").write_text(json.dumps({"model": {"provider": "custom", "base_url": PROXY}}))
    monkeypatch.setenv("HERMES_HOME", str(home))
    headers = merge_session_affinity_headers({}, "custom", PROXY, "root-session")
    assert HEADER not in (headers.get("extra_headers") or {})


def test_gateway_title_call_shares_the_chats_main_key(managed_home, out_of_turn, tmp_path):
    """One main chat, one ``main:*``: the background title call reuses the turn's declared gateway scope."""
    from agent import title_generator
    from agent.opencode_affinity import merge_session_affinity_headers
    from hermes_state import SessionDB

    db = SessionDB(db_path=tmp_path / "state.db")
    agent = _agent("gw-response-1")
    agent._session_db = db
    agent._gateway_session_key = "agent:main:telegram:dm:42"
    agent.platform = "telegram"
    titled = []

    def fake_call_llm(*, main_runtime=None, **_kwargs):
        titled.append(merge_session_affinity_headers({}, "custom", PROXY, (main_runtime or {}).get("session_id"))
                      ["extra_headers"][HEADER])
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"title": "Greeting"}'))])

    try:
        with patch.object(title_generator, "call_llm", fake_call_llm):
            turn = set(_sent(agent, "please summarise the quarterly report"))
            title_generator.wait_for_title_upgrades()
    finally:
        db.close()
    assert len(turn) == 1 and next(iter(turn)).startswith("main:gwk_")
    assert titled == list(turn)
