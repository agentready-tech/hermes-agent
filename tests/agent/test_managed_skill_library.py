"""Backend SYSTEM, assigned OPTIONAL and OWN resolution in an isolated profile."""

import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent import skill_library as library
from hermes_constants import reset_hermes_home_override, set_hermes_home_override

pytestmark = pytest.mark.platforms("posix")


def skill(name="required-example", kind="system", body="Shared procedure."):
    description = "Use the shared procedure."
    return {"name": name, "kind": kind, "description": description,
            "files": [{"path": "SKILL.md", "content":
                       f"---\nname: {name}\ndescription: {description}\n---\n\n{body}\n"}]}


def packet(skills, revision=1):
    _payload, raw = library.canonical_snapshot(skills)
    return {"schema": 2, "revision": revision, "digest": hashlib.sha256(raw).hexdigest(), "skills": skills}


def publish(home, skills, selected=(), revision=1, **assignment):
    value = packet(skills, revision)
    _payload, raw = library.canonical_snapshot(skills)
    root = library.custody_root(home)
    root.mkdir(parents=True, exist_ok=True)
    (root / "releases").mkdir(exist_ok=True)
    if not (root / ".read.lock").exists():
        (root / ".read.lock").write_bytes(b"")
        (root / ".read.lock").chmod(0o444)
    target = root / "releases" / value["digest"]
    if not target.exists():
        target.mkdir()
        (target / "release.json").write_bytes(raw)
        for row in skills:
            for item in row["files"]:
                path = target / row["kind"] / row["name"] / item["path"]
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(item["content"], encoding="utf-8", newline="")
        for current, _dirs, files in os.walk(target, topdown=False):
            for name in files:
                (Path(current) / name).chmod(0o444)
            Path(current).chmod(0o555)
    temporary = root / "next.json"
    temporary.write_text(json.dumps({"schema": 2, "revision": revision, "digest": value["digest"],
                                     "selectedOptional": list(selected), **assignment}))
    temporary.chmod(0o444)
    temporary.replace(root / "current.json")
    # Worker transport mirror shares the existing personal-skills mount without joining its index.
    exposed = [row for row in skills if row["kind"] == "system" or row["name"] in selected]
    _profile, resource_raw = library.canonical_snapshot(exposed)
    resource_root = library.resource_projection_root(home)
    resource_root.mkdir(parents=True, exist_ok=True)
    if not (resource_root / "projection.json").exists():
        (resource_root / "projection.json").write_bytes(b'{"purpose":"agentsee-managed-skill-resources","schema":1}')
        (resource_root / "projection.json").chmod(0o444)
    resource_target = resource_root / "releases" / hashlib.sha256(resource_raw).hexdigest()
    if not resource_target.exists():
        resource_target.mkdir(parents=True)
        (resource_target / "release.json").write_bytes(resource_raw)
        for row in exposed:
            for item in row["files"]:
                path = resource_target / row["kind"] / row["name"] / item["path"]
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(item["content"], encoding="utf-8", newline="")
        for current, _dirs, files in os.walk(resource_target, topdown=False):
            for name in files:
                (Path(current) / name).chmod(0o444)
            Path(current).chmod(0o555)
    return value, target


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "profile"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(library, "_CUSTODIAN_UID", os.getuid())
    token = set_hermes_home_override(home)
    from agent import skill_utils
    bundled = tmp_path / "bundled"
    own_skill(bundled, "image-bootstrap", "Image bootstrap.")
    monkeypatch.setattr(skill_utils, "get_system_skills_dir", lambda: bundled)
    (home / "config.yaml").write_text("skills:\n  disabled: [required-example]\nautonomous:\n  panel:\n    environment_id: env_" + "1" * 32 + "\n")
    try:
        yield home
    finally:
        reset_hermes_home_override(token)
        for current, dirs, files in os.walk(tmp_path):
            for name in dirs:
                if not (path := Path(current) / name).is_symlink():
                    path.chmod(0o755)
            for name in files:
                if not (path := Path(current) / name).is_symlink():
                    path.chmod(0o644)


def own_skill(root, name, body):
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "SKILL.md"
    path.write_text(skill(name, body=body)["files"][0]["content"])
    return path


def viewed(name):
    from tools.skills_tool import skill_view
    return json.loads(skill_view(name, preprocess=False))


def test_skill_refresh_reads_text_without_shell_or_setup(home, monkeypatch):
    from agent import skill_preprocessing
    from tools import skills_tool

    (home / "config.yaml").write_text("skills:\n  inline_shell: true\n", encoding="utf-8")
    path = own_skill(home / "skills", "readonly-example", "Current procedure.")

    def forbidden(*args, **kwargs):
        pytest.fail("a read-only skill refresh ran a setup or inline-shell step")

    monkeypatch.setattr(skill_preprocessing, "run_inline_shell", forbidden)
    monkeypatch.setattr(skills_tool, "_skill_readiness", forbidden)
    result = json.loads(skills_tool.skill_view("readonly-example", read_only=True))
    assert result["success"] and "Current procedure." in result["content"]
    path.write_text(path.read_text(encoding="utf-8") + "\n!`printf dynamic`\n", encoding="utf-8")
    result = json.loads(skills_tool.skill_view("readonly-example", read_only=True))
    assert not result["success"] and result["reload_required"]


def test_backend_system_set_replaces_bootstrap_including_empty_and_retirement(home):
    from agent.skill_utils import get_system_skill_names
    assert get_system_skill_names() == {"image-bootstrap"}
    publish(home, [skill()])
    assert get_system_skill_names() == {"required-example"}
    assert "Shared procedure." in viewed("required-example")["content"]
    publish(home, [], revision=2)
    assert get_system_skill_names() == set()
    assert "error" in viewed("image-bootstrap")
    assert "error" in viewed("required-example")


def test_system_cannot_be_shadowed_or_disabled_but_optional_only_when_selected(home):
    own_skill(home / "skills", "required-example", "OWN copy.")
    rows = [skill(), skill("optional-example", "optional", "Optional copy.")]
    publish(home, rows)
    assert "Shared procedure." in viewed("required-example")["content"]
    assert "error" in viewed("optional-example")
    publish(home, rows, ["optional-example"], revision=2)
    assert "Optional copy." in viewed("optional-example")["content"]
    own_skill(home / "skills", "optional-example", "OWN wins.")
    assert "OWN wins." in viewed("optional-example")["content"]
    publish(home, rows, revision=3)
    assert "OWN wins." in viewed("optional-example")["content"]


def test_reclassification_does_not_resurrect_source_mandatory(home):
    from agent.skill_utils import get_system_skill_names
    publish(home, [skill("image-bootstrap", "optional")])
    assert get_system_skill_names() == set()
    assert "error" in viewed("image-bootstrap")
    publish(home, [skill("image-bootstrap", "optional")], ["image-bootstrap"], revision=2)
    assert "Shared procedure." in viewed("image-bootstrap")["content"]
    assert get_system_skill_names() == set()


@pytest.mark.parametrize("selected", [["missing"], ["required-example"], ["optional-example", "optional-example"], [1]])
def test_unknown_system_duplicate_and_nonstring_assignments_refused(selected):
    value = packet([skill(), skill("optional-example", "optional")])
    with pytest.raises(library.SkillLibraryError, match="INVALID_SKILLS_ASSIGNMENT"):
        library.validate_selection(value, selected)


def test_schema_kind_and_canonical_order_are_bound_to_digest():
    rows = [skill("z-optional", "optional"), skill("a-system")]
    first = packet(rows)
    assert first["digest"] == packet(list(reversed(rows)))["digest"]
    rows[0]["kind"] = "system"
    assert packet(rows)["digest"] != first["digest"]
    with pytest.raises(library.SkillLibraryError, match="DIGEST_MISMATCH"):
        library.validate_library(first)


def test_bom_crlf_and_literal_placeholders_preserved():
    row = skill(body="${HERMES_SESSION_ID} !`printf fixture`\r\n")
    row["files"][0]["content"] = "\ufeff" + row["files"][0]["content"]
    value, raw = library.validate_library(packet([row]))
    assert value["skills"][0]["files"][0]["content"] == row["files"][0]["content"]
    assert b"\\r\\n" in raw


def test_published_read_and_preload_never_expand_template_or_shell(home, monkeypatch):
    from agent.skill_preprocessing import preprocess_skill_content
    body = "${HERMES_SESSION_ID} !`printf fixture`"
    _value, target = publish(home, [skill(body=body)])
    import agent.skill_preprocessing as preprocessing
    monkeypatch.setattr(preprocessing, "run_inline_shell", lambda *_a, **_kw: pytest.fail("executed inline shell"))
    content = preprocess_skill_content(body, target / "system" / "required-example", "session-value",
                                       {"template_vars": True, "inline_shell": True})
    assert content == body


def test_own_settings_view_stays_own_only_and_system_reader_is_backend(home):
    from hermes_runtime.skill_inventory import personal_inventory, system_inventory, system_content
    own_skill(home / "skills", "own-example", "Personal procedure.")
    publish(home, [skill(), skill("optional-example", "optional")], ["optional-example"])
    assert [r["name"] for r in personal_inventory(home)["skills"]] == ["own-example"]
    assert [r["name"] for r in system_inventory()["skills"]] == ["required-example"]
    assert system_content("required-example")["skill"]["origin"] == "system"


def test_corrupt_current_never_falls_back_to_image_or_claims_empty(home):
    from agent.skill_utils import get_system_skill_names
    from hermes_runtime.skill_inventory import SkillReadError, system_inventory
    publish(home, [skill()])
    current = library.custody_root(home) / "current.json"
    current.chmod(0o644)
    current.write_text("{}")
    current.chmod(0o444)
    with pytest.raises(library.SkillLibraryError):
        get_system_skill_names()
    assert library.load_library(home).status == "invalid"
    with pytest.raises(SkillReadError):
        system_inventory()


def test_ancestor_custody_and_immutable_resource_are_required(home):
    _value, target = publish(home, [skill()])
    assert library.load_library(home).status == "published"
    home.chmod(0o777)
    assert library.load_library(home).reason == "INVALID_SKILLS_UNTRUSTED_CUSTODY"
    home.chmod(0o700)
    (target / "system" / "required-example" / "SKILL.md").chmod(0o644)
    assert library.load_library(home).reason == "INVALID_SKILLS_UNTRUSTED_CUSTODY"


def test_pin_survives_atomic_switch_and_next_scope_reads_new_assignment(home):
    rows = [skill(), skill("optional-example", "optional")]
    publish(home, rows)
    with library.library_scope(home) as pinned:
        publish(home, rows, ["optional-example"], revision=2)
        assert library.current_library(home) is pinned
        assert pinned.selected_optional == ()
    assert library.load_library(home).selected_optional == ("optional-example",)


def test_agent_cannot_edit_create_or_archive_managed_path(home):
    from tools.skill_manager_tool import skill_manage
    from agent.skill_utils import is_protected_system_skill_path
    _value, target = publish(home, [skill()])
    assert is_protected_system_skill_path(target / "system" / "new-skill")
    result = json.loads(skill_manage(action="edit", name="required-example", content=skill(body="Changed.")["files"][0]["content"]))
    assert "read-only" in result["error"]


def test_settings_validator_uses_panel_environment_without_mail_store(home, monkeypatch):
    from hermes_runtime.workspace.control import response
    from hermes_runtime.workspace.service import Workspace
    monkeypatch.setattr(Workspace, "__init__", lambda *_a, **_kw: pytest.fail("mail store initialized"))
    request = {"operation": "skills_validate", "environmentId": "env_" + "1" * 32,
               "library": packet([skill()]), "selectedOptional": []}
    assert response(home, request)["value"]["valid"] is True
    request.update(library=packet([skill("aux", "optional"), skill("lead", "optional")]),
                   selectedOptional=["aux", "lead"], **profession("lead"))
    assert response(home, request)["value"]["selectedOptional"] == ["aux", "lead"]
    assert response(home, {**request, "primarySkill": "aux"}) == {"ok": False, "error": "INVALID_SKILLS_ASSIGNMENT"}
    assert response(home, {k: v for k, v in request.items() if k != "primarySkill"}) == {
        "ok": False, "error": "INVALID_SKILLS_ASSIGNMENT"}
    request["environmentId"] = "env_" + "2" * 32
    assert response(home, request) == {"ok": False, "error": "FORBIDDEN"}


def test_content_only_update_changes_live_prompt_delta_without_rewriting_stored_prompt(home):
    from agent.prompt_builder import build_skills_system_prompt
    from agent.skills_index_delta import stage_skills_index_note
    publish(home, [skill(body="Revision one.")])
    before = build_skills_system_prompt()
    assert "required-example" in before
    publish(home, [skill(body="Revision two.")], revision=2)
    after = build_skills_system_prompt()
    assert before != after
    agent = SimpleNamespace(valid_tool_names={"skills_list", "skill_view"}, platform="cli",
                            provider="custom", api_mode="chat_completions", session_id="fixture-session",
                            _session_db=SimpleNamespace(db_path=str(home / "state.db")))
    assert stage_skills_index_note(agent, before, []) is True
    assert "required-example" in agent._skills_index_note
    assert before != after and "Revision two." in viewed("required-example")["content"]


def test_explicit_prompt_home_cannot_reuse_launcher_projection(home, tmp_path):
    from agent.prompt_builder import build_skills_system_prompt
    publish(home, [skill("first-system")])
    other = tmp_path / "other-profile"
    other.mkdir(mode=0o700)
    publish(other, [skill("second-system")])
    prompt = build_skills_system_prompt(skills_dir_override=other / "skills")
    assert "second-system" in prompt and "first-system" not in prompt
    assert library.current_library().packages[0]["name"] == "first-system"


def test_shared_read_lease_prevents_writer_gc_until_reader_finishes(home):
    import fcntl
    publish(home, [skill()])
    with open(library.custody_root(home) / ".read.lock", "rb") as writer:
        with library.library_scope(home):
            with pytest.raises(BlockingIOError):
                fcntl.flock(writer.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(writer.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(writer.fileno(), fcntl.LOCK_UN)


def test_orchestration_requires_active_system_package_even_with_skill_view(home):
    from agent.skill_utils import get_system_skill_names, parse_frontmatter
    from hermes_runtime.standalone.instructions import install_main_delegation_instructions

    name = "dynamic-orchestration"
    content = (Path(__file__).resolve().parents[2] / "skills/agentsee" / name / "SKILL.md").read_text()
    metadata, _ = parse_frontmatter(content)
    package = {"name": name, "description": metadata["description"], "kind": "system",
               "files": [{"path": "SKILL.md", "content": content}]}

    def route_count():
        agent = SimpleNamespace(valid_tool_names={"skill_view"})
        install_main_delegation_instructions(agent)
        return agent.ephemeral_system_prompt.count("skill_view(name='dynamic-orchestration')")

    publish(home, [skill()])
    assert route_count() == 0
    publish(home, [package], revision=2)
    assert name in get_system_skill_names()
    assert viewed(name)["content"] == content
    assert route_count() == 1
    publish(home, [{**package, "kind": "optional"}], [name], revision=3)
    assert viewed(name)["content"] == content
    assert route_count() == 0


def test_google_main_pointer_follows_active_system_classification_only(home):
    from agent.skill_utils import get_system_skills_dir
    from hermes_runtime.standalone.instructions import (
        MAIN_DELEGATION_INSTRUCTIONS, MAIN_GOOGLE_BROWSER_LOGIN_INSTRUCTIONS,
        install_main_delegation_instructions,
    )
    name = "agentsee-google-browser-login"
    own_skill(get_system_skills_dir(), name, "Bootstrap Google procedure.")

    def fresh_main():
        agent = SimpleNamespace(platform="cli", side_agent=False, ephemeral_system_prompt="Attachment hint preserved.")
        install_main_delegation_instructions(agent)
        assert MAIN_DELEGATION_INSTRUCTIONS in agent.ephemeral_system_prompt
        assert "Attachment hint preserved." in agent.ephemeral_system_prompt
        return agent.ephemeral_system_prompt

    bootstrap = fresh_main()
    assert MAIN_GOOGLE_BROWSER_LOGIN_INSTRUCTIONS in bootstrap
    publish(home, [skill(name, "optional")], [name])
    assert MAIN_GOOGLE_BROWSER_LOGIN_INSTRUCTIONS not in fresh_main()
    assert MAIN_GOOGLE_BROWSER_LOGIN_INSTRUCTIONS in bootstrap
    publish(home, [skill(name)], revision=2)
    assert MAIN_GOOGLE_BROWSER_LOGIN_INSTRUCTIONS in fresh_main()
    publish(home, [], revision=3)
    assert MAIN_GOOGLE_BROWSER_LOGIN_INSTRUCTIONS not in fresh_main()


def test_shared_golden_packet_is_exact_canonical_contract():
    path = Path(__file__).parent / "fixtures" / "managed_skills_schema2.json"
    golden = json.loads(path.read_text())
    value, raw = library.validate_library(golden["library"])
    assert raw.decode("utf-8") == golden["canonicalUtf8"]
    assert hashlib.sha256(raw).hexdigest() == golden["current"]["digest"]
    assert library.validate_selection(value, golden["selectedOptional"]) == ("shared-selected",)


def test_empty_managed_index_receives_first_publish_and_optional_assignment(home):
    from agent.prompt_builder import build_skills_system_prompt
    from agent.skills_index_delta import stage_skills_index_note
    publish(home, [])
    before = build_skills_system_prompt()
    assert "<available_skills>" in before
    agent = SimpleNamespace(valid_tool_names={"skills_list", "skill_view"}, platform="cli",
                            provider="custom", api_mode="chat_completions", session_id="fixture-session",
                            _session_db=SimpleNamespace(db_path=str(home / "state.db")))
    publish(home, [skill()], revision=2)
    assert stage_skills_index_note(agent, before, []) is True
    assert "required-example" in agent._skills_index_note
    publish(home, [skill("optional-example", "optional")], revision=3)
    empty = build_skills_system_prompt()
    assert "optional-example" not in empty
    publish(home, [skill("optional-example", "optional")], ["optional-example"], revision=4)
    assert stage_skills_index_note(agent, empty, []) is True
    assert "optional-example" in agent._skills_index_note
    assert stage_skills_index_note(SimpleNamespace(valid_tool_names=set()), "No skill baseline.", []) is False


def test_unchanged_seed_hidden_but_customized_and_unknown_copies_remain_own(home):
    from tools.skills_sync import _dir_hash
    from hermes_runtime.skill_inventory import personal_inventory
    seed = own_skill(home / "skills", "seeded-example", "Original bundled procedure.")
    own_skill(home / "skills", "own-example", "Created for the user.")
    origin = _dir_hash(seed.parent)
    (home / "skills" / ".bundled_manifest").write_text("seeded-example:" + origin + "\n")
    assert "Original bundled" in viewed("seeded-example")["content"]
    selected = skill("seeded-example", "optional", "Selected backend procedure.")
    publish(home, [selected], ["seeded-example"])
    assert "Selected backend" in viewed("seeded-example")["content"]
    assert [row["name"] for row in personal_inventory(home)["skills"]] == ["own-example"]
    seed.write_text(skill("seeded-example", body="User customized copy.")["files"][0]["content"])
    assert "User customized" in viewed("seeded-example")["content"]
    assert {row["name"] for row in personal_inventory(home)["skills"]} == {"own-example", "seeded-example"}
    assert (home / "skills" / ".bundled_manifest").read_text().strip().endswith(origin)


def test_unknown_legacy_manifest_is_not_proof_of_bundled_ownership(home):
    own_skill(home / "skills", "legacy-example", "Preserved unknown legacy copy.")
    (home / "skills" / ".bundled_manifest").write_text("legacy-example\n")
    publish(home, [])
    assert "Preserved unknown" in viewed("legacy-example")["content"]


def profession(*names):
    return {"professionSkills": sorted(names), "primarySkill": names[0]}


@pytest.mark.parametrize("fields", [
    {"primarySkill": "lead"}, {"professionSkills": ["lead"]}, profession("lead", "lead"),
    {"primarySkill": None, "professionSkills": ["lead"]}, profession("other"),
    {"primarySkill": "lead", "professionSkills": None}, profession("lead", "other"),
    {"primarySkill": "lead", "professionSkills": ["lead", "extra"]},
    {"primarySkill": "lead", "professionSkills": ["extra"]}, profession("Lead"),
    {**profession("lead"), "extra": 1}, profession("required-example"),
])
def test_bad_assignment_freezes_skill_operations(home, fields):
    from agent.prompt_builder import build_skills_system_prompt
    from agent.skill_commands import get_skill_commands, build_preloaded_skills_prompt
    from tools.skills_tool import skills_list
    from tools.skill_manager_tool import skill_manage
    from tools.skill_usage import archive_skill

    path = own_skill(home / "skills", "mine", "Local.")
    publish(home, [skill(), *(skill(n, "optional") for n in ("lead", "extra", "other"))],
            ["extra", "lead"], **fields)
    assert library.load_library().status == "invalid"
    for result in (viewed("mine"), json.loads(skills_list()), json.loads(skill_manage("delete", "mine"))):
        assert "INVALID_SKILLS" in result["error"]
    for operation in (build_skills_system_prompt, get_skill_commands, lambda: build_preloaded_skills_prompt(["mine"])):
        with pytest.raises(library.SkillLibraryError):
            operation()
    assert not archive_skill("mine")[0] and path.exists()


def test_profession_turnover_across_all_loaders(home, tmp_path):
    from agent.prompt_builder import build_skills_system_prompt
    from cron.scheduler_prompt import _load_cron_skill_parts
    from agent.skill_commands import (get_skill_commands, build_skill_invocation_message,
                                      build_preloaded_skills_prompt, build_auto_load_prompt)
    from hermes_runtime.skill_inventory import personal_inventory
    from tools.skills_tool import skills_list, skill_view
    from tools.skill_manager_tool import apply_skill_pending

    names = ["aux-one", "aux-two", "lead-one", "lead-two", "personal"]
    rows = [skill(n, "optional", "Published " + n) for n in names]
    for row in rows:
        row["files"].append({"path": "references/info.md", "content": "Published resource"})
    local = {}

    def add(name):
        md = own_skill(home / "skills", name, "Local " + name)
        md.write_text(md.read_text().replace("Use the shared procedure.", "Local description " + name))
        (md.parent / "references").mkdir()
        (md.parent / "references/info.md").write_text("Local resource")
        local[md] = md.read_bytes()

    def check(name):
        assert "Local description " + name not in build_skills_system_prompt()
        assert name in build_skills_system_prompt()
        matches = [s for s in json.loads(skills_list())["skills"] if s["name"] == name]
        assert len(matches) == 1 and matches[0]["description"] == "Use the shared procedure."
        assert get_skill_commands()["/" + name]["description"] == "Use the shared procedure."
        for text in ("\n".join(_load_cron_skill_parts({}, [name])), viewed(name)["content"], build_skill_invocation_message("/" + name),
                     build_preloaded_skills_prompt([name])[0],
                     build_auto_load_prompt(user_config={"skills": {"auto_load": [name]}})[0]):
            assert "Published " + name in text and "Local " + name not in text
        assert json.loads(skill_view(name, file_path="references/info.md"))["content"] == "Published resource"
        assert next(s for s in personal_inventory(home)["skills"] if s["name"] == name)["shadowed"]

    for name in ("lead-one", "aux-one", "personal"):
        add(name)
    assert "Local description" in get_skill_commands()["/lead-one"]["description"]
    publish(home, rows, names, **profession("lead-one", "aux-one"))
    check("lead-one")
    check("aux-one")
    assert "Local personal" in viewed("personal")["content"]
    for name in ("lead-two", "aux-two"):
        add(name)
    publish(home, rows, names, 2, **profession("lead-two", "aux-two", "personal"))
    for name in ("lead-two", "aux-two", "personal"):
        check(name)
    assert "Local lead-one" in build_skill_invocation_message("/lead-one")
    other = tmp_path / "neighbor"
    other.mkdir()
    own_skill(other / "skills", "lead-two", "Neighbor text")
    publish(other, rows, names)
    token = set_hermes_home_override(other)
    try:
        assert "Neighbor text" in build_skill_invocation_message("/lead-two")
    finally:
        reset_hermes_home_override(token)
    publish(home, rows, names, 3, **profession("lead-two", "aux-two"))
    assert "Local personal" in build_skill_invocation_message("/personal")
    publish(home, rows, names[2:], 4, **profession("lead-two"))
    assert "Local aux-two" in viewed("aux-two")["content"]
    assert all(md.read_bytes() == original for md, original in local.items())
    assert json.loads(apply_skill_pending(dict(action="delete", name="aux-two")))["success"]


@pytest.mark.parametrize("source", ["project", "external", "create_dir", "local"])
def test_protected_aliases_and_disabled(home, monkeypatch, source):
    from agent import skill_utils, skill_commands
    from tools.skills_tool import skill_view
    root = home / ("skills" if source == "local" else source)
    if source != "local":
        getter = {"project": "get_project_skills_dirs", "external": "get_external_skills_dirs",
                  "create_dir": "get_skill_create_dir"}[source]
        monkeypatch.setattr(skill_utils, getter, lambda: root if source == "create_dir" else [root])
    monkeypatch.setattr(skill_utils, "_skills_cfg", lambda: {"disabled": ["required-example", "alias"]})
    row = skill("required-example", "optional", "Official")
    row["files"].append({"path": "references/help.md", "content": "Official help"})
    md = own_skill(root / "cat", "required-example", "Hidden")
    md.parent.rename(root / "cat/alias")
    (root / "shortcut").symlink_to(root / "cat/alias")
    (root / "flat.md").write_text((root / "cat/alias/SKILL.md").read_text())
    publish(home, [row], ["required-example"], **profession("required-example"))
    for name in ("required-example", "cat/alias", "alias", "shortcut", "flat"):
        assert "Official" in viewed(name)["content"]
        assert json.loads(skill_view(name, "references/help.md"))["content"] == "Official help"
        assert "Official" in skill_commands.build_preloaded_skills_prompt([name])[0]
    assert "/required-example" in skill_commands.get_skill_commands()
    publish(home, [row], [], 2)
    assert "disabled" in viewed("required-example")["error"]


def test_system_rank_and_duplicate_rejection(home):
    from agent.skill_utils import pick_skill_candidate, TIER_PROFESSION, TIER_SYSTEM
    assert pick_skill_candidate([(TIER_PROFESSION, "p", (), ""), (TIER_SYSTEM, "s", (), "")])[0] == 1
    with pytest.raises(library.SkillLibraryError):
        packet([skill(), skill("required-example", "optional")])


def test_mutations_include_aliases_and_replay_under_current_assignment(home):
    from tools.skill_manager_tool import skill_manage, apply_skill_pending
    from tools.skill_usage import archive_skill, restore_skill, _relocate

    root = home / "skills"
    path = own_skill(root / "area", "alias", "Original")
    path.write_text(path.read_text().replace("name: alias", "name: protected"))
    (path.parent / "references").mkdir()
    (path.parent / "references/info.md").write_text("Local")
    rows = [skill("protected", "optional"), skill("second", "optional")]
    publish(home, rows, ["protected", "second"], **profession("second"))
    pending = dict(action="patch", name="alias", old_string="Original", new_string="Edited")
    _, release = publish(home, rows, ["protected", "second"], 2, **profession("protected", "second"))

    def hashes():
        return {p: hashlib.sha256(p.read_bytes()).digest() for base in (release, path.parent)
                for p in base.rglob("*") if p.is_file()}

    before = hashes()
    refusal = "назначен профессией"
    for name in ("protected", "second", "alias", "area/alias"):
        for action in ("create", "edit", "patch", "delete", "write_file", "remove_file"):
            if action == "create" and "/" in name:
                continue  # create takes a bare name, category is a separate argument
            result = json.loads(skill_manage(action, name, file_path="references/info.md", file_content="changed"))
            assert refusal in result["error"]
    assert refusal in json.loads(apply_skill_pending(pending))["error"]
    assert refusal in archive_skill("alias")[1]
    assert refusal in restore_skill("protected")[1]
    assert refusal in _relocate(path.parent, root / "new", "alias", "archive")[1]
    assert refusal in _relocate(path.parent, root / "new", "alias", "restore")[1]
    assert refusal in _relocate(root / "area", root / "moved", "area", "archive")[1]
    assert hashes() == before

    def mutate(action, **args):
        return json.loads(apply_skill_pending(dict(action=action, name="mine", **args)))

    text = skill("mine", body="My notes")["files"][0]["content"]
    assert refusal in mutate("create", content=path.read_text())["error"]
    assert mutate("create", content=text)["success"]
    assert mutate("edit", content=text + "Edited")["success"]
    assert refusal in mutate("edit", content=path.read_text())["error"]
    assert refusal in mutate("write_file", file_path="SKILL.md", file_content=path.read_text())["error"]
    assert refusal in mutate("patch", old_string="name: mine", new_string="name: protected")["error"]
    batch = [dict(action="patch", name="mine", content=text), pending]
    assert refusal in mutate("batch", operations=batch)["error"]
    assert (root / "mine/SKILL.md").read_text().endswith("Edited")
    assert hashes() == before
    publish(home, rows, ["protected", "second"], 3)
    assert json.loads(apply_skill_pending(pending))["success"]
    assert "Edited" in path.read_text()


def test_loaded_tool_result_refreshes_without_history_write(home):
    from hermes_runtime.adapters.turn_instructions import snapshot_loaded_skills, refreshed_skill_content
    own_skill(home / "skills", "future", "Old copy")
    original = json.dumps(viewed("future"))
    messages = [{"role": "assistant", "tool_calls": [{"id": "call", "function": {
        "name": "skill_view", "arguments": json.dumps({"name": "future"})}}]},
        {"role": "tool", "tool_call_id": "call", "content": original}]
    publish(home, [skill("future", "optional", "New copy")], ["future"], **profession("future"))
    assert not snapshot_loaded_skills(SimpleNamespace(), messages, "task")
    updates = snapshot_loaded_skills(SimpleNamespace(_agentready_active_turn=object()), messages, "task")
    assert "New copy" in refreshed_skill_content(updates, messages[-1])
    assert messages[-1]["content"] == original and "Old copy" in original


def test_unavailable_snapshot_cannot_serve_cached_commands_or_mutate(home):
    from agent.skill_commands import get_skill_commands
    from tools.skill_manager_tool import skill_manage

    path = own_skill(home / "skills", "mine", "Original")
    publish(home, [skill("mine", "optional")], ["mine"], **profession("mine"))
    assert "/mine" in get_skill_commands()
    (library.custody_root() / "current.json").unlink()
    assert library.load_library().status == "unavailable"
    with pytest.raises(library.SkillLibraryError):
        get_skill_commands()
    assert "UNAVAILABLE" in viewed("mine")["error"]
    assert "UNAVAILABLE" in json.loads(skill_manage("delete", "mine"))["error"]
    assert path.exists()


def test_user_edit_remains_available_for_shadowed_own(home):
    from hermes_runtime.skill_inventory import personal_content
    from hermes_runtime.skill_edit import personal_update

    path = own_skill(home / "skills", "mine", "Original")
    publish(home, [skill("mine", "optional")], ["mine"], **profession("mine"))
    original = personal_content(home, "mine")
    personal_update(home, {"name": "mine", "content": original["content"].replace("Original", "User edit"),
                           "expectedSha256": original["sha256"]})
    assert "User edit" in path.read_text()
    assert "Shared procedure" in viewed("mine")["content"]


@pytest.mark.parametrize("action", ["write_file", "patch", "remove_file"])
def test_hidden_package_resource_cannot_be_changed_through_parent(home, action):
    from tools.skill_manager_tool import apply_skill_pending
    from tools.skills_tool import skill_view

    parent = own_skill(home / "skills", "mine", "My procedure").parent
    hidden = own_skill(parent / "area", "assigned", "Local procedure").parent
    (hidden / "references").mkdir()
    resource = hidden / "references/info.md"
    resource.write_text("Original")
    (parent / "references").symlink_to(hidden / "references")
    publish(home, [skill("assigned", "optional")], ["assigned"], **profession("assigned"))
    path = "references/info.md"
    assert "error" in json.loads(skill_view("mine", path))
    change = {"write_file": {"file_content": "Changed"}, "remove_file": {},
              "patch": {"old_string": "Original", "new_string": "Changed"}}[action]
    result = json.loads(apply_skill_pending(dict(action=action, name="mine", file_path=path, **change)))
    assert "назначен профессией" in result.get("error", "")
    assert resource.read_text() == "Original"


@pytest.mark.parametrize("variant", ["cr", "bom"])
def test_resulting_frontmatter_matches_on_disk_reader(home, variant):
    from tools.skill_manager_tool import apply_skill_pending

    md = own_skill(home / "skills", "mine", "My procedure")
    original = md.read_bytes()
    publish(home, [skill("assigned", "optional")], ["assigned"], **profession("assigned"))
    content = skill("assigned")["files"][0]["content"]
    payload = content.replace("\n", "\r") if variant == "cr" else "\ufeff\ufeff" + content
    result = json.loads(apply_skill_pending(dict(action="write_file", name="mine", file_path="SKILL.md",
                                                file_content=payload)))
    assert "назначен профессией" in result.get("error", "")
    assert md.read_bytes() == original


def test_batch_rollback_never_replaces_a_nested_assigned_copy(home):
    from tools.skill_manager_tool import apply_skill_pending

    parent = own_skill(home / "skills", "mine", "My procedure").parent
    hidden = own_skill(parent / "area", "assigned", "Local procedure")
    resource = hidden.parent / "notes.md"
    resource.symlink_to("SKILL.md")
    publish(home, [skill("assigned", "optional")], ["assigned"], **profession("assigned"))
    result = json.loads(apply_skill_pending(dict(action="batch", name="mine", operations=[
        dict(action="patch", old_string="My procedure", new_string="Changed"),
        dict(action="patch", old_string="name: mine", new_string="name: assigned"),
    ])))
    assert "назначен профессией" in result["error"]
    assert resource.is_symlink()
    assert "My procedure" in (parent / "SKILL.md").read_text()
