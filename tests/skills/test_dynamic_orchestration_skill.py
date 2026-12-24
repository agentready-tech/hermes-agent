"""A fresh profile can read the platform skill without installing a copy."""
import hashlib
import json

from agent.skill_utils import get_system_skill_names
from hermes_constants import reset_hermes_home_override, set_hermes_home_override
from tools.skills_tool import skill_view


def test_bootstrap_orchestration(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    token = set_hermes_home_override(tmp_path)
    try:
        assert "dynamic-orchestration" in get_system_skill_names()
        content = json.loads(skill_view(name="dynamic-orchestration"))["content"]
        assert hashlib.sha256(content.encode()).hexdigest() == (
            "eeb7ceac129b5491332635fdb85a4dce4589ea0f0515562ed5cfd41697c317f3"
        )
    finally:
        reset_hermes_home_override(token)
