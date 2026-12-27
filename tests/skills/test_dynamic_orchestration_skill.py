"""Orchestration is provided by the managed library only."""
import json

from agent.skill_utils import get_system_skill_names
from hermes_constants import reset_hermes_home_override, set_hermes_home_override
from tools.skills_tool import skill_view


def test_bootstrap_has_no_orchestration_copy(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    token = set_hermes_home_override(tmp_path)
    try:
        assert "dynamic-orchestration" not in get_system_skill_names()
        assert "content" not in json.loads(skill_view(name="dynamic-orchestration"))
    finally:
        reset_hermes_home_override(token)
