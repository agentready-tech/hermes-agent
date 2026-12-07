"""Hermes auxiliary tasks on a Gemini Antigravity main route (regression for AGE-35).

Every auxiliary task runs through Gemini Antigravity on the lightest model of the account's live catalog;
an unusable catalog is an explicit refusal, never another provider.
"""
import asyncio
import json

import pytest

from agent import auxiliary_client
from agent.agy_turn import acp_turn_scope
from agent.auxiliary_client import async_call_llm, call_llm
from hermes_constants import get_hermes_home
from hermes_runtime.standalone import agy_runtime
from providers.agy_catalog import Catalog
from providers.agy_policy import AgyError, LOCAL_ENDPOINT, PROVIDER
from tests.agent.agy_fixture import spawn_acp
from tests.agent.test_gemini_antigravity_transport import MESSAGES, TOOLS, Authority, fixture_catalog

pytestmark = pytest.mark.platforms("posix")

MAIN = {"provider": PROVIDER, "model": "gemini-4-neon", "base_url": LOCAL_ENDPOINT, "api_key": "local-process"}
FINAL = [("ok", '{"type":"final","answer":"Consolidated."}')]


class Recording(Authority):
    """Each spawn plays its own script and records the requested model."""

    def __init__(self, home, *scripts, catalog=None):
        super().__init__(home, ())
        self.scripts, self.models_requested = list(scripts), []
        self.catalog = catalog or fixture_catalog()

    def models(self, home, generation):
        assert self.active(home) == generation
        if isinstance(self.catalog, AgyError):
            raise self.catalog
        return self.catalog

    def spawn(self, home, generation, operation, prompt):
        assert self.active(home) == generation and operation == "inference"
        self.models_requested.append(json.loads(prompt)["model"])
        child = spawn_acp(home, self.scripts.pop(0), prompt)
        self.processes.append(child)
        return child


@pytest.fixture
def gemini_main(monkeypatch):
    def install(*scripts, catalog=None):
        authority = Recording(get_hermes_home(), *scripts, catalog=catalog)
        monkeypatch.setattr(agy_runtime, "admit", lambda *_: authority)
        return authority

    # No other provider may be consulted on a Gemini route.
    def other_provider(*_args, **_kwargs):
        raise AssertionError("a Gemini auxiliary task resolved another provider")

    monkeypatch.setattr(auxiliary_client, "_plan_aux_call", other_provider)
    monkeypatch.setattr(auxiliary_client, "resolve_provider_client", other_provider)
    return install


@pytest.mark.parametrize("task", ["memory_consolidation", "compression", "title_generation"])
def test_every_auxiliary_task_runs_on_the_lightest_catalog_model(gemini_main, task):
    authority = gemini_main(FINAL)
    route = {}
    response = call_llm(task=task, main_runtime=MAIN, messages=MESSAGES, route_info=route)
    assert response.choices[0].message.content == "Consolidated."
    assert authority.models_requested == ["gemini-4-hydrogen"]
    assert route == {"provider": PROVIDER, "model": "gemini-4-hydrogen"}


def test_async_auxiliary_task_takes_the_same_route(gemini_main):
    authority = gemini_main(FINAL)
    response = asyncio.run(async_call_llm(task="memory_consolidation", main_runtime=MAIN, messages=MESSAGES))
    assert response.choices[0].message.content == "Consolidated."
    assert authority.models_requested == ["gemini-4-hydrogen"]


def test_an_explicit_gemini_route_keeps_its_model(gemini_main):
    """The compressor's main-model retry pins the main runtime, agy:// endpoint included."""
    authority = gemini_main(FINAL)
    call_llm(task="compression", messages=MESSAGES, **MAIN)
    assert authority.models_requested == ["gemini-4-neon"]


def test_aux_call_leaves_the_parent_turns_open_session_alone(gemini_main):
    """memory_consolidation and title upgrades can run while the parent waits on a tool result."""
    tool = {"type": "tool_call", "id": "echo-1", "name": "fixture_echo", "arguments": {"text": "left"}}
    authority = gemini_main([("ok", json.dumps(tool)), ("canonical-followup", "left")], FINAL)
    parent = agy_runtime.profile_for(authority.home).create_client(cancelled=lambda: False)
    with acp_turn_scope():
        proposed = parent.create(model="gemini-4-neon", messages=MESSAGES, tools=TOOLS).choices[0].message
        turn, = authority.processes
        summary = call_llm(task="memory_consolidation", main_runtime=MAIN, messages=MESSAGES)
        assert summary.choices[0].message.content == "Consolidated."
        assert turn.poll() is None
        result = parent.create(model="gemini-4-neon", tools=TOOLS, messages=[
            *MESSAGES, proposed.model_dump(),
            {"role": "tool", "tool_call_id": proposed.tool_calls[0].id, "content": '{"text": "left"}'},
        ])
    assert result.choices[0].message.content == "Проверено ☃"
    assert authority.models_requested == ["gemini-4-neon", "gemini-4-hydrogen"]


@pytest.mark.parametrize(("catalog", "code"), [
    (Catalog((("gemini-pro-orchestrator", "Orchestrator"), ("claude-sonnet-5-5", "Claude")), "claude-sonnet-5-5"),
     "unsupported_model"),
    (AgyError("auth_required"), "auth_required"),
])
def test_no_usable_catalog_model_is_an_explicit_refusal(gemini_main, catalog, code):
    authority = gemini_main(catalog=catalog)
    with pytest.raises(AgyError) as failure:
        call_llm(task="memory_consolidation", main_runtime=MAIN, messages=MESSAGES)
    assert failure.value.code == code and not authority.processes


def test_runtime_without_a_requested_model_starts_on_the_catalog_default(gemini_main):
    gemini_main()
    assert agy_runtime.runtime(None)["model"] == "gemini-4-neon"
    assert agy_runtime.runtime("gemini-4-carbon")["model"] == "gemini-4-carbon"


def test_lightest_is_the_lightest_element_tier_then_the_newest_version():
    catalog = Catalog((("gemini-4-neon", "N"), ("gemini-4-carbon", "C"), ("gemini-4-hydrogen", "H"),
                       ("gemini-4.1-hydrogen", "H"), ("gemini-pro-orchestrator", "O"), ("gemini-3-hydrogen", "H"),
                       ("gemini-4-unobtainium", "U")), "gemini-4-neon")
    assert catalog.lightest() == "gemini-4.1-hydrogen"
    with pytest.raises(AgyError) as failure:
        Catalog((("gemini-4-neon", "N"),), "gemini-4-argon")
    assert failure.value.code == "protocol"
