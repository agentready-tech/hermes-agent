"""Assignment-wide reservations across persistent project turns (AGE-67)."""
import json

import pytest

from tests.hermes_runtime.test_assignments import _actor

pytest_plugins = ["tests.hermes_runtime.test_main_schedule_tools"]


@pytest.fixture
def actor(main_home):
    return _actor(main_home[1])


@pytest.mark.parametrize(("background", "expected"), [(None, True), (True, True), (False, False)])
def test_persistent_spawn_keeps_declared_wake_unless_explicitly_overridden(actor, monkeypatch, background, expected):
    from tools.delegate_tool import delegate_task
    from tools.delegate_project_store import _transaction
    monkeypatch.setattr("tools.delegate_projects._origin", lambda: {"wake": True})
    monkeypatch.setattr("tools.delegate_projects.recover_projects", lambda *_: [])
    options = {} if background is None else {"background": background}
    result = json.loads(delegate_task(goal="deliver", parent_agent=actor, **options))
    assert "projects" in result, result
    with _transaction() as conn:
        row = conn.execute("SELECT json_extract(origin_json,'$.wake') FROM delegated_project_messages").fetchone()
        assert bool(row[0]) is expected

