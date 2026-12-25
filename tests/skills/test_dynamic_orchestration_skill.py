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
            "7f2485d904504897f75ffb88979be8315a457c459cc3cf0985e14013f0ce5374"
        )
    finally:
        reset_hermes_home_override(token)
