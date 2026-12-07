"""Real ``delegate_task`` children route on their own ``X-AgentSee-Session-Id`` branch.

The managed inference proxy keeps one upstream session per branch: the main chat sends ``main:<root>``,
each delegated project ``subagent:<subagent_id>`` — on its first run and again when a persistent
project is resumed by a new parent process with a fresh child ``AIAgent``.
"""

import json

import pytest

PROXY = "https://panel.invalid/app/api/agents/env_fixture/inference/v1"
HEADER = "X-AgentSee-Session-Id"


@pytest.fixture
def managed_runtime(tmp_path, monkeypatch):
    from openai.types.chat import ChatCompletion
    from run_agent import AIAgent
    from tools import delegate_projects

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(json.dumps({
        "autonomous": {"panel": {"url": "https://panel.invalid", "environment_id": "env_fixture"}},
        "auxiliary": {"title_generation": {"enabled": False}},
        "compression": {"enabled": False},
        "delegation": {"worktree_isolation": False, "max_spawn_depth": 1},
    }))
    monkeypatch.setattr(delegate_projects, "_origin", lambda: {"wake": False})
    sent = []

    def model(self, payload, *args, **kwargs):
        sent.append((self.session_id, (payload.get("extra_headers") or {}).get(HEADER)))
        return ChatCompletion(id="agentsee-branch", object="chat.completion", created=1, model="gpt-4.1",
            choices=[{"index": 0, "message": {"role": "assistant", "content": f"Analysis {len(sent)}"},
                      "finish_reason": "stop"}],
            usage={"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110})

    monkeypatch.setattr(AIAgent, "_interruptible_api_call", model)
    monkeypatch.setattr(AIAgent, "_interruptible_streaming_api_call", model)
    opened = []

    def open_parent():
        from hermes_state import SessionDB

        db = SessionDB(db_path=tmp_path / "state.db")
        if db.get_session("main") is None:
            db.create_session("main", source="cli")
        parent = AIAgent(model="gpt-4.1", provider="custom", base_url=PROXY, api_key="test-only",
            api_mode="chat_completions", session_id="main", session_db=db, enabled_toolsets=["delegation"],
            skip_context_files=True, load_soul_identity=False, skip_memory=True, quiet_mode=True)
        opened.append((parent, db))
        return parent, db

    from gateway.session_finite import finite_turn_scope
    with finite_turn_scope(True):
        yield sent, open_parent
    for agent, db in opened:
        agent.close()
        db.close()


def test_delegated_project_keeps_its_branch_across_resume(managed_runtime):
    from tools.registry import registry

    sent, open_parent = managed_runtime
    parent, db = open_parent()
    parent.run_conversation("Plan the supplier analysis")
    assert sent == [("main", "main:main")]

    first = json.loads(registry.dispatch("delegate_task", {"goal": "Analyse the supplier offer"}, parent_agent=parent))
    assert not first.get("error"), first
    project = first["projects"][0]
    branch = f"subagent:{project['subagent_id']}"
    assert sent[1:] == [(project["session_id"], branch)]

    # Resume from a new parent process: the child is rebuilt from the project store.
    parent.close()
    db.close()
    parent, db = open_parent()
    resumed = json.loads(registry.dispatch("delegate_task", {
        "action": "send", "subagent_id": project["subagent_id"], "message": "Delivery moves to Monday",
        "event_id": "mail-1"}, parent_agent=parent))
    assert not resumed.get("error"), resumed
    assert sent[2:] == [(project["session_id"], branch)]

    parent.run_conversation("Summarise the project status")
    # Completion mail may add a model round; every main-chat request stays on the main branch.
    assert sent[3:] and set(sent[3:]) == {("main", "main:main")}
