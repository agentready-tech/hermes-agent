"""Focused regressions for Clean Assignments, cron expiration, and deterministic stop-gate nudges."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
from queue import Queue
from types import SimpleNamespace

import pytest

from hermes_runtime.adapters.assignments_turn import review_open_assignments, run_turn_segment
from hermes_runtime.sessions import HOME_SESSION_ID
from tools.assignments import AssignmentStore, dispatch, is_assignment_id, migrate_legacy_goals
from tools.async_delegation import restore_undelivered_completions
from tools.delegate_mail import mail_action
from tools.delegate_mail_store import MailStore
from tools.delegate_project_store import ProjectStore, _transaction
from tools.delegate_projects import project_action, recover_project_work

pytest_plugins = ["tests.hermes_runtime.test_main_schedule_tools"]


def _actor(db, sid=HOME_SESSION_ID, **extra):
    defaults = {
        "_session_db": db,
        "session_id": sid,
        "platform": "gateway",
        "side_agent": False,
        "_persist_disabled": False,
        "_interrupt_requested": False,
        "ephemeral_system_prompt": "",
        "valid_tool_names": ("delegate_task", "cronjob_manage"),
        "enabled_toolsets": ["delegation", "cronjob"],
        "disabled_toolsets": [],
        "_delegate_depth": 0,
    }
    defaults.update(extra)
    return SimpleNamespace(**defaults)


def test_subagent_and_cron_wakes_never_mute_assistant_replies(main_home):
    from gateway.run_notifications import _watch_notification_metadata
    from gateway.config import Platform

    _, db = main_home
    actor = _actor(db)
    with AssignmentStore(actor) as astore:
        asgn = astore.open(title="Slotegrator check", goal="Check API health", criteria="Report status")
    aid = asgn["assignment_id"]
    with ProjectStore(actor) as pstore:
        worker = pstore.create("slot-worker", "Run check", "", assignment_id=aid)
        mid = pstore.enqueue(worker, "Check endpoint", {"assignment_id": aid, "wake": True}, assignment_id=aid)

    # Local notification metadata no longer suppresses cards or tags project_goal
    meta = _watch_notification_metadata(
        {"parent_session_id": HOME_SESSION_ID, "session_key": "home", "goal": "Run check"},
        SimpleNamespace(platform=Platform.LOCAL),
    )
    assert meta.get("notification_category") != "project_goal"
    assert meta.get("display_kind") == "async_result" or "notification_category" not in meta

    # run_turn_segment never sets _mute_notification_reply and attaches assignment state cleanly
    seen = {}

    def proceed(msg, **kw):
        seen["prompt"] = msg
        seen["persist_user_message"] = kw.get("persist_user_message")
        seen["muted"] = getattr(actor, "_mute_notification_reply", False)
        return {"final_response": "Endpoint returned 200 OK.", "messages": [], "completed": True}

    raw_wake = f"[ASYNC DELEGATION COMPLETE — {mid}]\nWorker finished."
    res = run_turn_segment(actor, proceed, raw_wake)
    assert res["final_response"] == "Endpoint returned 200 OK."
    assert seen["muted"] is False
    assert seen["persist_user_message"] == raw_wake
    assert aid in seen["prompt"] and "Slotegrator check" in seen["prompt"]
    assert aid in actor._touched_assignment_ids


def test_strict_id_separation_and_subagent_list_filtering(main_home):
    _, db = main_home
    actor = _actor(db)
    opened = json.loads(dispatch(actor, {
        "action": "assignment",
        "op": "open",
        "title": "Audit partner logs",
        "goal": "Inspect errors and summarize",
    }))
    assert opened["success"] is True
    aid = opened["assignment"]["assignment_id"]
    assert is_assignment_id(aid)

    for action in ("send", "read", "stop", "archive"):
        with pytest.raises(ValueError, match="assignment ID, not a subagent worker ID"):
            project_action(actor, action, subagent_id=aid, message="hello")

    listed = project_action(actor, "list")
    assert all(row["subagent_id"] != aid for row in listed["projects"])


def test_legacy_goal_migration_heals_hybrid_slotegrator_rows_and_pub_admissions(main_home):
    _, db = main_home
    hybrid_id = "project-" + "a" * 32
    pure_goal_id = "project-" + "b" * 32
    expected_hybrid_asgn = "asgn-" + "a" * 32
    expected_pure_asgn = "asgn-" + "b" * 32
    worker_id = "project-" + "c" * 32

    with _transaction() as conn:
        now = 1700000000.0
        # 1. Pure legacy Goal row
        conn.execute(
            "INSERT INTO delegated_projects(subagent_id,parent_session_id,project_key,session_id,goal,"
            "archived,paused,workspace_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (pure_goal_id, HOME_SESSION_ID, "goal:slotegrator", pure_goal_id, "Investigate Slotegrator webhook",
             0, 0, json.dumps({
                 "goal_state": {
                     "status": "running",
                     "stage": "Checking API",
                     "contract": {"outcome": "Fix webhook retries", "verification": "200 ACK observed", "constraints": "No prod writes"},
                     "source": {"kind": "tracker", "id": "SLOT-42"},
                 }
             }), now, now),
        )
        # 2. Hybrid row (Slotegrator bug: row had both goal_state AND real subagent messages)
        conn.execute(
            "INSERT INTO delegated_projects(subagent_id,parent_session_id,project_key,session_id,goal,"
            "archived,paused,workspace_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (hybrid_id, HOME_SESSION_ID, "hybrid-worker", hybrid_id, "Check partner queue",
             0, 0, json.dumps({
                 "cwd": "/tmp",
                 "goal_state": {"status": "waiting", "stage": "Pending verification", "contract": {"outcome": "Verify queue"}},
             }), now, now),
        )
        conn.execute(
            "INSERT INTO delegated_project_messages(message_id,subagent_id,content,origin_json,accepted_at,state) "
            "VALUES (?,?,?,?,?,?)",
            ("project-msg-" + "d" * 32, hybrid_id, "Run partner check",
             json.dumps({"goal_project_id": pure_goal_id, "wake": True}), now, "completed"),
        )
        # 3. Child worker owned by pure legacy Goal
        conn.execute(
            "INSERT INTO delegated_projects(subagent_id,parent_session_id,project_key,session_id,goal,"
            "archived,paused,workspace_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (worker_id, HOME_SESSION_ID, "real-worker", worker_id, "Fetch logs",
             0, 0, json.dumps({"goal_owner_id": pure_goal_id}), now, now),
        )
        # 4. Stale internal:goal-publication admission
        conn.execute(
            "INSERT INTO session_admissions(admission_id,request_id,principal_id,target_session_id,"
            "lineage_json,payload_json,payload_digest,intent,status,owner_epoch) VALUES (?,?,?,?,?,?,?,'queue','queued',1)",
            ("pub-adm-1", "pub-req-1", "internal:goal-publication", HOME_SESSION_ID,
             json.dumps([HOME_SESSION_ID]), json.dumps({"text": "checkpoint"}), "digest-1"),
        )

    actor = _actor(db)
    with AssignmentStore(actor) as astore:
        asgns = {row["assignment_id"]: row for row in astore.list(include_closed=True)}
        assert expected_pure_asgn in asgns
        assert asgns[expected_pure_asgn]["tracker_ref"] == "SLOT-42"
        assert asgns[expected_pure_asgn]["criteria"] == "200 ACK observed"
        assert expected_hybrid_asgn in asgns
        assert asgns[expected_hybrid_asgn]["status"] == "waiting"

    # Second call is a clean no-op
    with _transaction() as conn:
        assert migrate_legacy_goals(conn) is False
        adm_status = conn.execute("SELECT status, outcome FROM session_admissions WHERE admission_id='pub-adm-1'").fetchone()
        assert tuple(adm_status) == ("terminal", "cancelled")

    # Hybrid worker keeps its messages while losing goal_state so it shows up as a real worker
    with ProjectStore(actor) as pstore:
        sub_ids = {p["subagent_id"]: p for p in pstore.projects()}
        assert pure_goal_id not in sub_ids
        assert hybrid_id in sub_ids
        assert worker_id in sub_ids and sub_ids[worker_id]["assignment_id"] == expected_pure_asgn


def test_deterministic_stop_gate_nudges_once_for_stalled_active_assignment(main_home):
    from agent.turn_stop_gates import apply_stop_gates
    from tools.cronjob_tools import cronjob

    _, db = main_home
    actor = _actor(
        db,
        _flush_messages_to_session_db=lambda *_a, **_kw: True,
        _emit_interim_assistant_message=lambda *_a, **_kw: None,
        _interim_content_was_streamed=lambda *_a, **_kw: False,
        model="gpt-4.1",
        max_iterations=10,
        iteration=1,
    )
    with AssignmentStore(actor) as astore:
        aid = astore.open(title="Finish deployment check", goal="Verify health")["assignment_id"]

    # Case 1: Active, touched, 0 workers, 0 timers -> nudges ONCE via apply_stop_gates
    actor._touched_assignment_ids = {aid}
    actor._assignment_nudges = 0
    msgs = [{"role": "user", "content": "Do it"}]
    final_msg = {"role": "assistant", "content": "Checking..."}
    verdict = apply_stop_gates(
        actor, final_msg, final_response="Checking...", messages=msgs, conversation_history=[],
        pending_verification_response=None, pending_verification_response_previewed=False,
    )
    assert verdict.continue_turn is True
    assert aid in msgs[-1]["content"]
    assert actor._assignment_nudges == 1

    # Second stop in same turn does NOT nudge again
    verdict2 = apply_stop_gates(
        actor, final_msg, final_response="Done now.", messages=msgs, conversation_history=[],
        pending_verification_response=None, pending_verification_response_previewed=False,
    )
    assert verdict2.continue_turn is False
    assert verdict2.final_response == "Done now."

    # Case 2: Running worker suppresses nudge
    actor._assignment_nudges = 0
    with ProjectStore(actor) as pstore:
        worker = pstore.create("bg-worker", "Work", "", assignment_id=aid)
        mid = pstore.enqueue(worker, "Do work", {"assignment_id": aid}, assignment_id=aid)
    assert review_open_assignments(actor) is None

    # Complete worker, add active timer -> suppresses nudge
    with _transaction() as conn:
        conn.execute("UPDATE delegated_project_messages SET state='completed' WHERE message_id=?", (mid,))
    cron_res = json.loads(cronjob(action="create", assignment_id=aid, schedule="every 15m", prompt="Poll partner"))
    assert cron_res["success"] is True
    assert review_open_assignments(actor) is None

    # Close assignment -> cron job removed and no nudge
    with AssignmentStore(actor) as astore:
        astore.close(aid, outcome="done")
    assert review_open_assignments(actor) is None


def test_cron_expires_at_and_assignment_sync_plus_no_reply(main_home, monkeypatch):
    from cron import jobs as cron_jobs
    from gateway.response_filters import is_intentional_silence_agent_result, silence_allowed
    from hermes_runtime.standalone.events import admit_cron
    from tools.cronjob_tools import cronjob

    _, db = main_home
    actor = _actor(db)
    with AssignmentStore(actor) as astore:
        aid = astore.open(title="Wait for webhook", goal="Poll status until confirmed")["assignment_id"]

    # Naive or past expires_at rejected
    past = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    with pytest.raises(ValueError, match="timezone"):
        cron_jobs.create_job("Poll", "every 5m", expires_at="2030-01-01T00:00:00")
    with pytest.raises(ValueError, match="future"):
        cron_jobs.create_job("Poll", "every 5m", expires_at=past)

    now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(cron_jobs, "_hermes_now", lambda: now)
    monkeypatch.setattr("hermes_time.now", lambda: now)

    deadline = (now + timedelta(minutes=20)).isoformat()
    res = json.loads(cronjob(
        action="create", assignment_id=aid, schedule="every 5m", prompt="Check status", expires_at=deadline,
    ))
    assert res["success"] is True
    job_id = res["job_id"]
    assert res["job"]["assignment_id"] == aid
    assert res["job"]["expires_at"].startswith("2026-06-01T12:20:00")

    # Move past deadline -> get_due_jobs auto-disables job and returns []
    later = now + timedelta(minutes=25)
    monkeypatch.setattr(cron_jobs, "_hermes_now", lambda: later)
    monkeypatch.setattr("hermes_time.now", lambda: later)
    due = cron_jobs.get_due_jobs()
    assert all(j["id"] != job_id for j in due)
    expired = cron_jobs.get_job(job_id)
    assert expired["enabled"] is False and expired["state"] == "completed"
    admitted = admit_cron(expired, execution_id="late-check")
    assert admitted[0] is False

    # Quiet poll NO_REPLY is preserved as intentional silence for automation wakes
    assert silence_allowed("async_delegation_complete", False) is True
    assert is_intentional_silence_agent_result({"final_response": "NO_REPLY"}, "NO_REPLY") is True


def test_nested_child_cannot_manage_assignments_and_inherits_assignment_id(main_home):
    _, db = main_home
    aid = "asgn-" + "e" * 32
    child = _actor(db, session_id="child-worker", platform="subagent", _delegate_depth=1, _assignment_id=aid)
    res = json.loads(dispatch(child, {"action": "assignment", "op": "open", "title": "Child"}))
    assert "error" in res


def test_read_and_closed_completions_dedupe_wakes(main_home):
    from types import SimpleNamespace
    from gateway.session_automation import mailbox_wake_disposition
    from tools.async_delegation import _initialize_schema
    from tools.delegate_project_store import ProjectStore
    from tools.delegate_projects import project_action

    _, db = main_home
    with _transaction() as conn:
        _initialize_schema(conn)
    actor = _actor(db)
    with AssignmentStore(actor) as astore:
        aid = astore.open(title="Dedupe check", goal="Run worker and finish once")["assignment_id"]
    with ProjectStore(actor) as pstore:
        running = pstore.create("still-running", "Work", None, assignment_id=aid)
        running_mid = "project-msg-" + "1" * 32
        done_list = pstore.create("done-via-list", "Done 1", None, assignment_id=aid)
        done_list_mid = "project-msg-" + "2" * 32
        done_read = pstore.create("done-via-read", "Done 2", None, assignment_id=aid)
        done_read_mid = "project-msg-" + "3" * 32
        done_close = pstore.create("done-via-close", "Done 3", None, assignment_id=aid)
        done_close_mid = "project-msg-" + "4" * 32

    now = 1700000000.0
    with _transaction() as conn:
        for proj, mid, state, dstate in (
            (running, running_mid, "running", "pending"),
            (done_list, done_list_mid, "completed", "pending"),
            (done_read, done_read_mid, "completed", "delivered"),
            (done_close, done_close_mid, "completed", "pending"),
        ):
            rjson = json.dumps({"status": "completed", "summary": f"Summary {mid[-4:]}"}) if state == "completed" else None
            conn.execute(
                "INSERT INTO delegated_project_messages(message_id,subagent_id,content,origin_json,options_json,"
                "state,accepted_at,completed_at,result_json,assignment_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (mid, proj["subagent_id"], "go", json.dumps({"assignment_id": aid}), "{}", state, now, now, rjson, aid),
            )
            conn.execute(
                "INSERT INTO async_delegations(delegation_id,origin_session,origin_ui_session_id,"
                "parent_session_id,origin_session_id,state,dispatched_at,updated_at,delivery_state) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (mid, "agentready:home", "agentready_home", "agentready_home", "agentready_home", state, now, now, dstate),
            )

    authority = SimpleNamespace(db=db, logical_owner=lambda sid: sid)
    ref = SimpleNamespace(session_id="agentready_home")

    def wake_state(mid):
        payload = {"local_automation_v1": {
            "owner": "agentready_home",
            "identity": json.dumps(["async_delegation", mid, ""], separators=(",", ":")),
        }}
        return mailbox_wake_disposition(authority, ref, payload)

    # Reading done-via-read directly suppresses only its completion; running & unread stay awake.
    project_action(actor, "read", subagent_id=done_read["subagent_id"])
    assert wake_state(done_read_mid) == "consumed"
    assert wake_state(running_mid) is None
    assert wake_state(done_list_mid) is None

    # Listing summarizes done-via-list (and skips running worker).
    project_action(actor, "list")
    assert wake_state(done_list_mid) == "consumed"
    assert wake_state(running_mid) is None

    # Mark done-via-close unread again, then close assignment -> suppresses remaining terminal completion.
    with _transaction() as conn:
        conn.execute("UPDATE async_delegations SET delivery_state='delivered' WHERE delegation_id=?", (done_close_mid,))
    assert wake_state(done_close_mid) is None
    with AssignmentStore(actor) as astore:
        astore.close(aid, outcome="done")
    assert wake_state(done_close_mid) == "consumed"
    assert wake_state(running_mid) is None


def _inline_workers(monkeypatch):
    """Run project inputs inline with a canned completion; the claim/settle path stays real."""
    from tools import delegate_projects

    ran = []

    def run(_parent, store, project, message, _child, text, *, sync_join=None):
        ran.append(text)
        result = {"status": "completed", "summary": "done: " + text, "subagent_id": project["subagent_id"],
                  "session_id": project["session_id"], "message_id": message["message_id"]}
        store.settle(project, message, result, sync_join=sync_join)
        return result

    monkeypatch.setattr(delegate_projects, "_origin", lambda: {"wake": False})
    monkeypatch.setattr(delegate_projects, "_build_child",
                        lambda _p, _s, _proj, message: (SimpleNamespace(close=lambda: None, model=None), message["content"]))
    monkeypatch.setattr(delegate_projects, "_run", run)
    return ran


def _block(actor, aid):
    with AssignmentStore(actor) as astore:
        return astore.update(aid, status="blocked", blocker="Need the partner key", unblock="User sends the key")


def _pending_rows(aid):
    with _transaction() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM delegated_project_messages WHERE assignment_id=? AND state='pending'", (aid,),
        ).fetchone()[0]


@pytest.mark.parametrize("route", ["explicit", "project_fallback"])
def test_send_to_blocked_assignment_reactivates_and_runs(main_home, monkeypatch, route):
    _, db = main_home
    actor = _actor(db)
    ran = _inline_workers(monkeypatch)
    with AssignmentStore(actor) as astore:
        aid = astore.open(title="Slotegrator webhook", goal="Fix webhook retries")["assignment_id"]
    spawned = project_action(actor, "spawn", tasks=[{"goal": "Inspect webhook", "project": "slot"}], assignment_id=aid)
    sub = spawned["projects"][0]["subagent_id"]
    _block(actor, aid)

    explicit = aid if route == "explicit" else None
    sent = project_action(actor, "send", subagent_id=sub, message="Here is the key", assignment_id=explicit)

    entry = sent["projects"][0]
    assert entry["assignment_id"] == aid
    assert entry["status"] == "completed" and "pending_reason" not in entry
    assert ran[-1] == "Here is the key"
    with AssignmentStore(actor) as astore:
        saved = astore.get(aid)
    assert (saved["status"], saved["blocker"], saved["unblock"]) == ("active", "", "")


@pytest.mark.parametrize("status", ["blocked", "waiting"])
def test_spawn_on_blocked_or_waiting_assignment_reactivates_and_runs(main_home, monkeypatch, status):
    _, db = main_home
    actor = _actor(db)
    ran = _inline_workers(monkeypatch)
    with AssignmentStore(actor) as astore:
        aid = astore.open(title="Partner logs", goal="Summarize errors")["assignment_id"]
        astore.update(aid, status=status, blocker="x", unblock="y")

    spawned = project_action(actor, "spawn", tasks=[{"goal": "Fetch logs", "project": "logs"}], assignment_id=aid)

    assert spawned["projects"][0]["status"] == "completed"
    assert ran == ["Fetch logs"]
    with AssignmentStore(actor) as astore:
        assert astore.get(aid)["status"] == "active"


def test_paused_assignment_rejects_spawn_and_send_without_queueing(main_home, monkeypatch):
    _, db = main_home
    actor = _actor(db)
    _inline_workers(monkeypatch)
    with AssignmentStore(actor) as astore:
        aid = astore.open(title="Paused work", goal="Hold")["assignment_id"]
    sub = project_action(actor, "spawn", tasks=[{"goal": "First", "project": "p"}], assignment_id=aid)["projects"][0]["subagent_id"]
    with AssignmentStore(actor) as astore:
        astore.pause(aid)

    with pytest.raises(ValueError, match="paused"):
        project_action(actor, "spawn", tasks=[{"goal": "Second", "project": "q"}], assignment_id=aid)
    with pytest.raises(ValueError, match="paused"):
        project_action(actor, "send", subagent_id=sub, message="More")
    assert _pending_rows(aid) == 0
    with AssignmentStore(actor) as astore:
        assert astore.get(aid)["status"] == "paused"


def test_invalid_spawn_or_send_leaves_blocked_assignment_blocked(main_home, monkeypatch):
    _, db = main_home
    actor = _actor(db)
    _inline_workers(monkeypatch)
    with AssignmentStore(actor) as astore:
        aid = astore.open(title="Blocked", goal="Wait for user")["assignment_id"]
    sub = project_action(actor, "spawn", tasks=[{"goal": "First", "project": "p"}], assignment_id=aid)["projects"][0]["subagent_id"]
    _block(actor, aid)

    with pytest.raises(ValueError, match="nonempty goal"):
        project_action(actor, "spawn", tasks=[{"goal": "  "}], assignment_id=aid)
    with pytest.raises(ValueError, match="nonempty project message"):
        project_action(actor, "send", subagent_id=sub, message="  ", assignment_id=aid)
    with AssignmentStore(actor) as astore:
        saved = astore.get(aid)
    assert (saved["status"], saved["blocker"]) == ("blocked", "Need the partner key")


def test_unclaimed_input_reports_pending_reason_and_warns(main_home, monkeypatch, caplog):
    from tools import delegate_tool_registry

    _, db = main_home
    actor = _actor(db)
    _inline_workers(monkeypatch)
    sub = project_action(actor, "spawn", tasks=[{"goal": "First", "project": "busy"}])["projects"][0]["subagent_id"]
    with _transaction() as conn:
        conn.execute("UPDATE delegated_project_messages SET state='running',owner_pid=NULL WHERE subagent_id=?", (sub,))
    monkeypatch.setattr("tools.delegate_project_store._owner_liveness", lambda: (lambda *_: True))

    with caplog.at_level("WARNING", logger="tools.delegate_projects"):
        busy = project_action(actor, "send", subagent_id=sub, message="Second")["projects"][0]
    assert (busy["status"], busy["pending_reason"]) == ("pending", "subagent_busy")
    assert any("subagent_busy" in r.getMessage() and busy["message_id"] in r.getMessage() for r in caplog.records)

    monkeypatch.setattr(delegate_tool_registry, "_spawn_paused", True)
    caplog.clear()
    with caplog.at_level("WARNING", logger="tools.delegate_projects"):
        paused = project_action(actor, "spawn", tasks=[{"goal": "Other", "project": "idle"}])["projects"][0]
    assert (paused["status"], paused["pending_reason"]) == ("pending", "spawn_paused")
    assert any("spawn_paused" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("held", ["blocked", "paused"])
def test_resuming_held_assignment_starts_pending_inputs_and_cron(main_home, monkeypatch, held):
    from cron import jobs as cron_jobs
    from tools.cronjob_tools import cronjob

    _, db = main_home
    actor = _actor(db)
    ran = _inline_workers(monkeypatch)
    with AssignmentStore(actor) as astore:
        aid = astore.open(title="Held", goal="Resume later")["assignment_id"]
        astore.update(aid, status=held)
    job_id = json.loads(cronjob(action="create", assignment_id=aid, schedule="every 15m", prompt="Poll"))["job_id"]
    cron_jobs.set_assignment_jobs_paused(aid, True)
    with ProjectStore(actor) as pstore:
        worker = pstore.create("held-worker", "Work", None, assignment_id=aid)
        mid = pstore.enqueue(worker, "Held input", {"wake": False}, assignment_id=aid)

    res = json.loads(dispatch(actor, {"action": "assignment", "op": "update", "assignment_id": aid, "status": "active"}))

    assert res["success"] is True
    assert ran == ["Held input"]
    with ProjectStore(actor) as pstore:
        assert pstore.message(mid)["state"] == "completed"
    assert cron_jobs.get_job(job_id)["enabled"] is True


def test_close_done_cancels_only_this_assignments_pending_inputs(main_home):
    _, db = main_home
    actor = _actor(db)
    with AssignmentStore(actor) as astore:
        aid = astore.open(title="Closing", goal="Finish")["assignment_id"]
        other = astore.open(title="Other", goal="Keep going")["assignment_id"]
    with ProjectStore(actor) as pstore:
        worker = pstore.create("closing-worker", "Work", None, assignment_id=aid)
        pending = pstore.enqueue(worker, "Late input", {"wake": False}, assignment_id=aid)
        finished = pstore.enqueue(worker, "Done input", {"wake": False}, assignment_id=aid)
        sibling = pstore.create("other-worker", "Work", None, assignment_id=other)
        kept = pstore.enqueue(sibling, "Other input", {"wake": False}, assignment_id=other)
    with _transaction() as conn:
        conn.execute("UPDATE delegated_project_messages SET state='completed' WHERE message_id=?", (finished,))

    with AssignmentStore(actor) as astore:
        astore.close(aid, outcome="done")

    with ProjectStore(actor) as pstore:
        assert pstore.message(pending)["state"] == "cancelled"
        assert pstore.message(finished)["state"] == "completed"
        assert pstore.message(kept)["state"] == "pending"


def test_rejected_dispatch_reports_its_error_as_pending_reason(main_home, monkeypatch, caplog):
    from tools import delegate_projects

    _, db = main_home
    actor = _actor(db)
    _inline_workers(monkeypatch)
    error = "Async delegation capacity reached (3)"
    monkeypatch.setattr(delegate_projects, "_dispatch_origin", lambda _parent, _background: {"wake": True})
    monkeypatch.setattr("tools.async_delegation.dispatch_async_delegation",
                        lambda **_kw: {"status": "rejected", "error": error})

    with caplog.at_level("WARNING", logger="tools.delegate_projects"):
        entry = project_action(actor, "spawn", tasks=[{"goal": "Busy pool", "project": "pool"}])["projects"][0]

    assert (entry["status"], entry["pending_reason"]) == ("pending", error)
    assert any(error in r.getMessage() for r in caplog.records)


def test_replayed_send_or_spawn_keeps_blocked_assignment_blocked(main_home, monkeypatch):
    _, db = main_home
    actor = _actor(db)
    _inline_workers(monkeypatch)
    with AssignmentStore(actor) as astore:
        aid = astore.open(title="Replay", goal="Retry safely")["assignment_id"]
    task = {"goal": "Inspect webhook", "project": "replay"}
    first = project_action(actor, "spawn", tasks=[task], assignment_id=aid)["projects"][0]
    sent = project_action(actor, "send", subagent_id=first["subagent_id"], message="Go", event_id="evt-1")["projects"][0]
    _block(actor, aid)

    assert project_action(actor, "spawn", tasks=[task], assignment_id=aid)["projects"][0]["message_id"] == first["message_id"]
    replay = project_action(actor, "send", subagent_id=first["subagent_id"], message="Go", event_id="evt-1")
    assert replay["projects"][0]["message_id"] == sent["message_id"]
    with AssignmentStore(actor) as astore:
        saved = astore.get(aid)
    assert (saved["status"], saved["blocker"], saved["unblock"]) == ("blocked", "Need the partner key", "User sends the key")


def test_send_to_archived_project_leaves_blocked_assignment_blocked(main_home, monkeypatch):
    _, db = main_home
    actor = _actor(db)
    _inline_workers(monkeypatch)
    with AssignmentStore(actor) as astore:
        aid = astore.open(title="Archived worker", goal="Wait")["assignment_id"]
    sub = project_action(actor, "spawn", tasks=[{"goal": "First", "project": "old"}], assignment_id=aid)["projects"][0]["subagent_id"]
    project_action(actor, "archive", subagent_id=sub)
    _block(actor, aid)

    with pytest.raises(ValueError, match="archived"):
        project_action(actor, "send", subagent_id=sub, message="More", assignment_id=aid)
    with AssignmentStore(actor) as astore:
        assert astore.get(aid)["status"] == "blocked"


@pytest.mark.parametrize("held", ["blocked", "paused"])
def test_nested_subagent_work_never_changes_held_assignment(main_home, monkeypatch, held):
    _, db = main_home
    actor = _actor(db)
    _inline_workers(monkeypatch)
    with AssignmentStore(actor) as astore:
        aid = astore.open(title="Nested", goal="Parent decides")["assignment_id"]
        astore.update(aid, status=held)
    child = _actor(db, session_id="child-worker", platform="subagent", _delegate_depth=1, _assignment_id=aid)

    entry = project_action(child, "spawn", tasks=[{"goal": "Child work", "project": "nested"}])["projects"][0]

    assert (entry["status"], entry["pending_reason"]) == ("pending", "assignment_paused")
    with AssignmentStore(actor) as astore:
        assert astore.get(aid)["status"] == held


def test_unblocking_resumes_only_assignment_paused_cron_jobs(main_home):
    from cron import jobs as cron_jobs
    from tools.cronjob_tools import cronjob

    _, db = main_home
    actor = _actor(db)
    with AssignmentStore(actor) as astore:
        aid = astore.open(title="Timers", goal="Poll")["assignment_id"]
    manual = json.loads(cronjob(action="create", assignment_id=aid, schedule="every 15m", prompt="Manual"))["job_id"]
    auto = json.loads(cronjob(action="create", assignment_id=aid, schedule="every 15m", prompt="Auto"))["job_id"]
    cron_jobs.pause_job(manual, reason="user asked")
    cron_jobs.set_assignment_jobs_paused(aid, True)
    _block(actor, aid)

    dispatch(actor, {"action": "assignment", "op": "update", "assignment_id": aid, "status": "active"})

    assert cron_jobs.is_job_runnable(cron_jobs.get_job(auto)) is True
    assert cron_jobs.is_job_runnable(cron_jobs.get_job(manual)) is False


def test_legacy_project_id_resume_starts_held_inputs(main_home, monkeypatch):
    _, db = main_home
    actor = _actor(db)
    ran = _inline_workers(monkeypatch)
    with AssignmentStore(actor) as astore:
        aid = astore.open(title="Legacy", goal="Old id")["assignment_id"]
    _block(actor, aid)
    with ProjectStore(actor) as pstore:
        worker = pstore.create("legacy-worker", "Work", None, assignment_id=aid)
        pstore.enqueue(worker, "Held legacy input", {"wake": False}, assignment_id=aid)

    legacy = "project-" + aid.removeprefix("asgn-")
    res = json.loads(dispatch(actor, {"action": "assignment", "op": "update", "assignment_id": legacy, "status": "active"}))

    assert res["assignment"]["status"] == "active"
    assert ran == ["Held legacy input"]


def test_pending_reason_names_paused_and_archived_workers(main_home, monkeypatch):
    _, db = main_home
    actor = _actor(db)
    _inline_workers(monkeypatch)
    sub = project_action(actor, "spawn", tasks=[{"goal": "First", "project": "stopped"}])["projects"][0]["subagent_id"]
    project_action(actor, "stop", subagent_id=sub)

    entry = project_action(actor, "spawn", tasks=[{"goal": "Again", "project": "stopped"}])["projects"][0]
    assert (entry["status"], entry["pending_reason"]) == ("pending", "subagent_paused")

    with ProjectStore(actor) as pstore:
        receipt = pstore.message(entry["message_id"])
        with _transaction() as conn:
            conn.execute("UPDATE delegated_projects SET archived=1 WHERE subagent_id=?", (sub,))
        assert pstore.pending_reason(receipt) == "subagent_archived"


# AGE-45: mailbox receipts survive holds without blocking deployment.
@pytest.fixture
def worker(main_home, monkeypatch):
    _, db = main_home
    actor = _actor(db)
    _inline_workers(monkeypatch)
    with AssignmentStore(actor) as store:
        aid = store.open(title="Worker", goal="Handle mail")["assignment_id"]
    project = project_action(actor, "spawn", tasks=[{"goal": "Start", "project": "worker"}],
                             assignment_id=aid)["projects"][0]
    return actor, aid, project["subagent_id"]


def _live_mail_inputs(actor, sub):
    return [tuple(row) for row in actor._session_db._read_all(
        "SELECT state,owner_pid,published FROM delegated_project_messages WHERE subagent_id=? "
        "AND state IN ('pending','running')", (sub,),
    )]


@pytest.mark.parametrize("status", ["blocked", "paused"])
def test_held_mail_without_owner(worker, status):
    actor, aid, sub = worker
    with AssignmentStore(actor) as store:
        store.update(aid, status=status)
    sent = mail_action(actor, "message", sub, "First", event_id="evt")
    mail_action(actor, "message", sub, "Second")
    for _ in range(2):
        recover_project_work(actor)
    assert _live_mail_inputs(actor, sub) == []
    assert sent["pending_reason"] == "assignment_" + status
    with AssignmentStore(actor) as store:
        assert store.get(aid)["status"] == status
    assert actor._session_db._read_one(
        "SELECT content FROM delegation_mail WHERE message_id=? AND delivered_at IS NULL", (sent["message_id"],)
    )[0] == "First"


def _record_delivery(actor, monkeypatch):
    """Replace only the child model boundary. Stage mail and acknowledge real native history."""
    from tools.delegate_mail_work import stage_mail_input

    delivered = []
    db = actor._session_db

    def build(parent, store, project, message):
        sid = project["session_id"]
        if not db.get_session(sid):
            db.create_session(sid, source="delegate", parent_session_id=parent.session_id,
                              model_config={"_delegate_from": parent.session_id})
        child = _actor(db, sid, model=None)
        text, metadata = stage_mail_input(child, message, [])
        db.append_message(sid, "user", text, platform_message_id=message["message_id"],
                          display_kind="agent_message", display_metadata=metadata)
        with MailStore(child) as mail:
            mail.acknowledge_recorded()
        delivered.append(text)
        return child, text

    monkeypatch.setattr("tools.delegate_projects._build_child", build)
    return delivered


@pytest.mark.parametrize("status", ["active", "waiting"])
def test_open_mail_delivered_once_and_replay_cannot_unblock(worker, monkeypatch, status):
    actor, aid, sub = worker
    delivered = _record_delivery(actor, monkeypatch)
    with AssignmentStore(actor) as store:
        store.update(aid, status=status)
        sent = mail_action(actor, "message", sub, "Answer", event_id="evt")
        recover_project_work(actor)
        assert store.get(aid)["status"] == status
        store.update(aid, status="blocked")
        replay = mail_action(actor, "message", sub, "Answer", event_id="evt")
        assert replay["message_id"] == sent["message_id"]
        with pytest.raises(ValueError, match="different"):
            mail_action(actor, "message", sub, "Conflict", event_id="evt")
        assert store.get(aid)["status"] == "blocked"
    recover_project_work(actor)
    assert len(delivered) == 1 and "Answer" in delivered[0]
    assert _live_mail_inputs(actor, sub) == []


@pytest.mark.parametrize("status", ["blocked", "paused", "done", "cancelled", "archived"])
def test_legacy_wakes_retired_without_parent_turn(worker, monkeypatch, status):
    actor, aid, sub = worker
    delivered = _record_delivery(actor, monkeypatch)
    db = actor._session_db
    sent = mail_action(actor, "message", sub, "Saved before restart")
    if status == "archived":
        project_action(actor, "archive", subagent_id=sub)
    else:
        with AssignmentStore(actor) as store:
            store.update(aid, status=status)

    # Recreate pre-upgrade unscoped mail and two pending attempts after the status transition.
    mid = sent["message_id"]
    with _transaction() as conn:
        conn.execute("UPDATE delegation_mail SET origin_json='{}' WHERE message_id=?", (mid,))
        for i in range(2):
            conn.execute(
                "INSERT INTO delegated_project_messages(message_id,subagent_id,assignment_id,event_key,"
                "content,origin_json,options_json,accepted_at) VALUES (?,?,?,?,?,'{}',?,1)",
                (f"old-{i}", sub, aid, f"mail-wake:{mid}:retry:{i}", "Wake",
                 json.dumps({"agent_mail_wake": True, "agent_mail_id": mid})),
            )
    assert _live_mail_inputs(actor, sub) == [("pending", None, 0)] * 2
    restore_undelivered_completions(Queue())
    restore_undelivered_completions(Queue())
    assert _live_mail_inputs(actor, sub) == []
    reason = "project_archived" if status == "archived" else "assignment_" + status
    rows = db._read_all("SELECT state,published,result_json FROM delegated_project_messages WHERE subagent_id=? "
                        "AND message_id LIKE 'old-%'", (sub,))
    assert [(r[0], r[1], json.loads(r[2])["reason"]) for r in rows] == [("cancelled", 1, reason)] * 2
    recover_project_work(actor)
    assert delivered == []
    assert db._read_one("SELECT content FROM delegation_mail WHERE message_id=?", (mid,))[0] == "Saved before restart"
    if status in {"blocked", "paused"}:
        dispatch(actor, {"action": "assignment", "op": "update", "assignment_id": aid, "status": "active"})
        assert len(delivered) == 1 and "Saved before restart" in delivered[0]
    else:
        with pytest.raises(ValueError, match="closed|Recipient"):
            mail_action(actor, "message", sub, "Too late")
    assert _live_mail_inputs(actor, sub) == []


def test_hold_between_selection_and_insert_or_claim(worker, monkeypatch):
    from tools.async_delegation import _MAX_DELIVERY_ATTEMPTS
    from tools.delegate_mail_work import ensure_mail_input

    actor, aid, sub = worker
    delivered = _record_delivery(actor, monkeypatch)
    mail_action(actor, "message", sub, "Keep through holds")
    with ProjectStore(actor) as projects, AssignmentStore(actor) as assignments:
        project = projects.get(sub)
        enqueue = projects.enqueue

        def block_before_insert(*args, **kwargs):
            assignments.update(aid, status="blocked")
            return enqueue(*args, **kwargs)

        with monkeypatch.context() as race:
            race.setattr(projects, "enqueue", block_before_insert)
            assert ensure_mail_input(actor, projects, project) is None
        assert _live_mail_inputs(actor, sub) == []
        for _ in range(_MAX_DELIVERY_ATTEMPTS):
            assignments.update(aid, status="active")
            mid = ensure_mail_input(actor, projects, project)
            assert projects.message(mid)["state"] == "pending"
            assignments.update(aid, status="blocked")
            assert projects.message(mid)["state"] == "cancelled"
        assignments.update(aid, status="active")
        mid = ensure_mail_input(actor, projects, project)
        claimed = projects.claim(project)
        assignments.update(aid, status="paused")
        assert projects.message(mid)["state"] == "running"
        projects.release(claimed)
        assert projects.message(mid)["state"] == "cancelled"
        assignments.update(aid, status="active")
    recover_project_work(actor)
    assert len(delivered) == 1 and "Keep through holds" in delivered[0]
    assert _live_mail_inputs(actor, sub) == []


def test_shared_worker_resumes_mail_for_its_explicit_assignment(worker, monkeypatch):
    actor, default, sub = worker
    with AssignmentStore(actor) as store:
        other = store.open(title="Other", goal="Separate task")["assignment_id"]
        store.update(default, status="blocked")
        store.update(other, status="paused")
    peer = project_action(actor, "spawn", tasks=[{"goal": "Help", "project": "peer"}])["projects"][0]
    delivered = _record_delivery(actor, monkeypatch)
    sender = _actor(actor._session_db, peer["session_id"], _delegate_depth=1, _assignment_id=other)
    sent = mail_action(sender, "message", sub, "For the other task", event_id="peer")
    assert sent["pending_reason"] == "assignment_paused"
    assert mail_action(sender, "message", sub, "For the other task", event_id="peer")["message_id"] == sent["message_id"]
    assert _live_mail_inputs(actor, sub) == []
    dispatch(actor, {"action": "assignment", "op": "update", "assignment_id": other, "status": "waiting"})
    assert len(delivered) == 1 and "For the other task" in delivered[0]
    with AssignmentStore(actor) as store:
        assert store.get(default)["status"] == "blocked"


@pytest.mark.asyncio
@pytest.mark.parametrize(("interim", "streaming"), [(False, False), (True, False), (True, True)])
async def test_assignment_update_then_silence_keeps_report_for_telegram_and_panel(
    main_home, monkeypatch, interim, streaming,
):
    import asyncio

    from gateway import delivery_ledger
    from gateway.config import Platform
    from gateway.platforms.event import MessageEvent
    from gateway.run import GatewayRunner
    from gateway.session_authority import initialize_session_authority
    from openai.types.chat import ChatCompletion
    from hermes_runtime.adapters.main_history import history_page
    from run_agent import AIAgent
    from tests.hermes_runtime.test_busy_telegram_replies import _Telegram
    from tests.waiting import async_wait_until

    home, db = main_home
    monkeypatch.setenv("OPENAI_API_KEY", "fixture")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "42")
    monkeypatch.setattr(delivery_ledger, "_db_path", lambda: home / "state.db")
    (home / "config.yaml").write_text(json.dumps({
        "gateway": {"multiplex_profiles": False},
        "model": {"provider": "custom", "default": "gpt-4.1", "base_url": "http://127.0.0.1:9/v1"},
        "terminal": {"backend": "local", "cwd": str(home)}, "compression": {"enabled": False},
        "streaming": {"enabled": streaming}, "auxiliary": {"title_generation": {"enabled": False}},
        "display": {"interim_assistant_messages": interim},
    }))
    runner = GatewayRunner()
    authority = await initialize_session_authority(runner, profile_id=str(home), instance_id="assignment", db=db)
    adapter = _Telegram()
    adapter.gateway_runner = runner
    runner.adapters[Platform.TELEGRAM] = adapter
    runner._wire_adapter_handlers(adapter)
    source = adapter.build_source(chat_id="42", chat_type="dm", user_id="42")
    first = MessageEvent(text="Review the build", source=source, message_id="101")
    with AssignmentStore(_actor(db)) as store:
        aid = store.open(title="Check build", goal="Compare build inputs")["assignment_id"]

    report = "Build inputs match. The remaining check needs access to the builder."
    update = {"action": "assignment", "op": "update", "assignment_id": aid, "status": "blocked",
              "stage": "Compared inputs", "blocker": "Missing access", "unblock": "Grant access"}
    responses = iter([
        {"content": "Started."},
        {"content": report},
        {"content": None, "tool_calls": [{"id": "update", "type": "function",
            "function": {"name": "delegate_task", "arguments": json.dumps(update)}}]},
        {"content": "NO_REPLY"},
        {"content": "NO_REPLY"},
    ])

    def model(*args, **kwargs):
        message = {"role": "assistant", **next(responses)}
        reason = "tool_calls" if message.get("tool_calls") else "stop"
        return ChatCompletion(id="fixture", object="chat.completion", created=1, model="gpt-4.1",
            choices=[{"index": 0, "message": message, "finish_reason": reason}],
            usage={"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110})

    monkeypatch.setattr(AIAgent, "_interruptible_api_call", model)
    monkeypatch.setattr(AIAgent, "_interruptible_streaming_api_call", model)
    await adapter.handle_message(first)
    live = authority.sessions[HOME_SESSION_ID]
    await async_wait_until(lambda: adapter.replies and live.task.done(), timeout=15, what="initial reply")
    adapter.replies.clear()
    wake = "[AgentReady event]\n" + json.dumps({"metadata": {"assignment_id": aid}}) + "\nWorker finished"
    event = MessageEvent(text=wake, source=source, internal=True, metadata={
        "gateway_session_key": adapter._event_session_key(first), "gateway_session_id": HOME_SESSION_ID})
    await authority.admit_automation(adapter, event, json.dumps(["async_delegation", "fixture", ""]))
    await asyncio.wait_for(live.task, timeout=15)
    with AssignmentStore(_actor(db)) as store:
        assert store.get(aid)["status"] == "blocked"
    assert [reply[1] for reply in adapter.replies] == [report]
    # A later quiet wake on the same cached agent must not resend the report.
    await authority.admit_automation(adapter, event, json.dumps(["async_delegation", "recheck", ""]))
    await asyncio.wait_for(live.task, timeout=15)
    assert [reply[1] for reply in adapter.replies] == [report]
    texts = [row.get("text") for row in history_page(db, HOME_SESSION_ID, home)["messages"]]
    assert texts.count(report) == 1
    assert "NO_REPLY" not in texts


@pytest.mark.parametrize(("candidate", "muted", "final"), [
    ("NO_REPLY", False, "NO_REPLY"),
    ("Private diagnostic", True, "NO_REPLY"),
    ("Preliminary result", False, "Revised result"),
])
def test_assignment_check_respects_silence_and_revisions(main_home, candidate, muted, final):
    _, db = main_home
    actor = _actor(db, _mute_notification_reply=muted)
    with AssignmentStore(actor) as store:
        aid = store.open(title="Check build", goal="Verify build")["assignment_id"]

    def proceed(prompt, **kwargs):
        assert review_open_assignments(actor, candidate)
        return {"completed": True, "final_response": final}

    result = run_turn_segment(actor, proceed, "Check", persist_user_display_metadata={"assignment_id": aid})
    assert result["final_response"] == final


def _assignment(actor, op, **args):
    response = json.loads(dispatch(actor, {"op": op, **args}))
    assert "error" not in response, response
    return response["assignment"]


def test_required_children_tracker_and_revision(main_home):
    actor = _actor(main_home[1])
    root = _assignment(actor, "open", title="Release", required_steps=["dev", "qa"], revision="H1")
    aid = root["assignment_id"]
    args = dict(title="Work", parent_assignment_id=aid, tracker_ref="issue", revision="H1")
    dev = _assignment(actor, "open", **args, step_key="dev")
    assert _assignment(actor, "open", **args, step_key="dev") == dev
    with AssignmentStore(actor) as store:
        with pytest.raises(ValueError, match="qa"):
            store.update(aid, status="done", result="ok")
        store.close(dev["assignment_id"], result="H1")
        with pytest.raises(ValueError, match="qa"):
            store.close(aid, result="ok")
        qa = store.open(**args, step_key="qa")
        store.close(qa["assignment_id"], outcome="cancelled")
        with pytest.raises(ValueError, match="qa"):
            store.close(aid, result="ok")
        qa = store.open(**args, step_key="qa")
        store.close(qa["assignment_id"], result="passed")
        with pytest.raises(ValueError, match="result"):
            store.close(aid)
        store.update(aid, revision="H2")
        with pytest.raises(ValueError, match="qa"):
            store.close(aid, result="ok")
        assert store.get(aid)["status"] == "active"


def test_replacement_fences_stale_claim(main_home, monkeypatch):
    actor = _actor(main_home[1])
    monkeypatch.setattr("tools.delegate_projects.recover_projects", lambda *_: [])
    aid = _assignment(actor, "open", title="Release")["assignment_id"]

    def spawn(name, **kwargs):
        return project_action(actor, "spawn", tasks=[{"goal": "work", "project": name}], assignment_id=aid, **kwargs)[
            "projects"
        ][0]

    first = spawn("A")
    with ProjectStore(actor) as projects, AssignmentStore(actor) as store:
        project = projects.get(first["subagent_id"])
        old = projects.claim(project)
        second = spawn("B", replace_generation=first["generation"])
        assert second["generation"] == first["generation"] + 1
        third = spawn("A", replace_generation=second["generation"])
        assert third["generation"] == second["generation"] + 1
        assert not projects.settle(project, old, {"status": "completed", "session_id": "obsolete"})
        assert projects.get(first["subagent_id"])["session_id"] == first["session_id"]
        assert store.get(aid)["report_id"] is None
        assert projects.claim(project)["message_id"] == third["message_id"]


def _claim_child(actor, aid, key, **options):
    from tools.delegate_projects import _enqueue_spawn

    with ProjectStore(actor) as projects:
        projects.report_id = None
        projects.replace_generation = options.get("replace_generation")
        entry = _enqueue_spawn(
            actor, projects, [{"goal": key, "project": key}], {"wake": False, "mail_results": True}, aid
        )[0]
        project = projects.get(entry["subagent_id"])
        claim = projects.claim(project)
        child = _actor(
            actor._session_db,
            project["session_id"],
            platform="subagent",
            side_agent=True,
            _delegate_depth=actor._delegate_depth + 1,
            _delegate_role="orchestrator",
            _assignment_id=aid,
            _persistent_project_id=project["subagent_id"],
            _assignment_claim=claim["claim_token"],
            _delegation_id=entry["message_id"],
        )
        return child, project, claim


def test_nested_active_owner_and_dynamic_transfer(main_home, monkeypatch):
    from tools.assignments import native_schema
    from tools.delegate_tool import DELEGATE_TASK_SCHEMA

    monkeypatch.setattr("tools.delegate_tool._get_max_spawn_depth", lambda: 3)
    actor = _actor(main_home[1])
    root = _assignment(actor, "open", title="Release", required_steps=["dev", "review", "qa"])["assignment_id"]
    owner, _, _ = _claim_child(actor, root, "orchestrator")
    schema = native_schema(owner, [{"function": DELEGATE_TASK_SCHEMA}])
    assert "assignment" in schema[0]["function"]["parameters"]["properties"]["action"]["enum"]
    children = [_assignment(owner, "open", title=key, step_key=key) for key in ("dev", "review", "qa")]
    assert all(c["parent_assignment_id"] == root for c in children)
    dev = children[0]["assignment_id"]
    worker, project, _ = _claim_child(owner, dev, "worker")
    for key in ("backend", "frontend"):
        assert _assignment(worker, "open", title=key)["parent_assignment_id"] == dev
    with AssignmentStore(worker) as store:
        assert {a["title"] for a in store.list()} == {"dev", "backend", "frontend"}
        with pytest.raises(ValueError):
            store.update(dev, criteria="rewrite")
        with pytest.raises(ValueError):
            store.get(children[1]["assignment_id"])
    with monkeypatch.context() as patch:
        patch.setattr("tools.delegate_tool._get_max_spawn_depth", lambda: 2)
        assert "error" in json.loads(dispatch(worker, {"op": "open", "title": "too deep"}))
    with monkeypatch.context() as patch:
        patch.setattr("tools.delegate_tool._get_orchestrator_enabled", lambda: False)
        assert "error" in json.loads(dispatch(owner, {"op": "open", "title": "disabled"}))
    new, _, _ = _claim_child(actor, root, "replacement", replace_generation=1)
    with AssignmentStore(new) as store, ProjectStore(new) as projects:
        assert store.get(dev)["title"] == "dev"
        assert projects.get(project["subagent_id"])["parent_session_id"] == new.session_id
    with AssignmentStore(owner) as store, ProjectStore(owner) as projects:
        assert not store.list() and not projects.projects()
        with pytest.raises(ValueError):
            store.close(dev)


def _settle_report(actor, project, message, text="H1"):
    from tools.delegate_mail_work import prepare_result_mail

    result = {"status": "completed", "summary": text, "session_id": project["session_id"]}
    envelope = prepare_result_mail(actor, project, message, result)
    with ProjectStore(actor) as projects:
        assert projects.settle(project, message, result, result_envelope=envelope)
    return message["message_id"]


def _send_claim(actor, project, aid, text, report_id=None):
    from tools.delegate_projects import _enqueue_send

    with ProjectStore(actor) as projects:
        projects.report_id = report_id
        projects.replace_generation = None
        _enqueue_send(
            actor,
            projects,
            project["subagent_id"],
            text,
            {"mail_results": True, "wake": False},
            "return:" + report_id if report_id else None,
            aid,
        )
        return projects.claim(project)


def test_progress_replay_wait_sibling_and_new_evidence(main_home):
    actor = _actor(main_home[1])
    aid = _assignment(actor, "open", title="Review", revision="H1")["assignment_id"]
    _, project, message = _claim_child(actor, aid, "review")
    sibling = _assignment(actor, "open", title="Other")["assignment_id"]
    for index, count in enumerate([0, 1, 2, 3, 0, 1, 2, 3]):
        key = "H1" if index < 4 else "H2"
        if index:
            message = _send_claim(actor, project, aid, "Recheck")
        mid = _settle_report(actor, project, message, text=f"Checked again {index}")
        with AssignmentStore(actor) as store:
            args = dict(accept_report_id=mid, reason="verified", evidence=key)
            decision = store.update(aid, **args)
            assert decision["idle_count"] == count
            assert bool(decision.get("escalation")) == (count == 3)
            assert not store.update(aid, **args).get("escalation")
            if count == 2:
                store.update(aid, status="waiting", blocker="human", unblock="confirm")
                store.update(sibling, stage="Next")
                actor._touched_assignment_ids = {aid}
                assert review_open_assignments(actor) is None
                assert store.get(aid)["idle_count"] == 2
            if count == 3:
                assert decision["status"] == "blocked" and _pending_rows(aid) == 0


def test_nested_finish_and_human_acceptance(main_home):
    actor = _actor(main_home[1])
    aid = _assignment(
        actor, "open", title="Release", revision="H1", requires_human=True, required_steps=["dev", "review", "qa"]
    )["assignment_id"]
    owner, root_project, root_message = _claim_child(actor, aid, "orchestrator")
    assert "review" in review_open_assignments(owner)
    assert review_open_assignments(owner) is None
    workers = {}
    for key in ("dev", "review", "qa"):
        child = _assignment(owner, "open", title=key, step_key=key, revision="H1")
        cid = child["assignment_id"]
        _, project, message = _claim_child(owner, cid, key)
        mid = _settle_report(owner, project, message, "defect" if key == "qa" else "H1")
        workers[key] = cid, project, mid
        with AssignmentStore(owner) as store:
            with pytest.raises(ValueError):
                store.close(cid)
            if key != "qa":
                store.update(cid, accept_report_id=mid, reason="verified")
    with AssignmentStore(actor) as store:
        store.update(aid, revision="H2")
        with pytest.raises(ValueError, match="user turn"):
            store.update(aid, human_approved=True, revision="H2")
    for key, (cid, project, old) in workers.items():
        with AssignmentStore(owner) as store:
            store.update(cid, revision="H2")
            with pytest.raises(ValueError):
                store.close(cid, accept_report_id=old, reason="verified")
            claim = _send_claim(owner, project, cid, "QA defect. Check H2", old)
            assert claim["subagent_id"] == project["subagent_id"]
            mid = _settle_report(owner, project, claim, "H2")
            store.close(cid, accept_report_id=mid, reason="H2 passed")
    with AssignmentStore(actor) as store:

        def approve(prompt, **kwargs):
            store.update(aid, human_approved=True, revision="H2")
            return {"completed": True}

        run_turn_segment(actor, approve, "I approve H2", persist_user_platform_id="human-2")
        _settle_report(actor, root_project, root_message, "H1")
        with pytest.raises(ValueError, match="Stale"):
            store.close(aid, accept_report_id=root_message["message_id"], reason="old revision")
        resumed = _send_claim(actor, root_project, aid, "Confirm H2", root_message["message_id"])
        mid = _settle_report(actor, root_project, resumed, "H2 ready")
        assert store.close(aid, accept_report_id=mid, reason="verified")["human_input"] == 1


@pytest.mark.parametrize("raw_first", [True, False])
def test_pre_tree_database_reopens_through_both_initializers(tmp_path, raw_first):
    import sqlite3
    from hermes_state import SessionDB
    from tools.async_delegation import _initialize_schema

    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE assignments(assignment_id TEXT PRIMARY KEY, parent_session_id TEXT NOT NULL,
            title TEXT NOT NULL,goal TEXT NOT NULL, tracker_ref TEXT, status TEXT, created_at REAL NOT NULL, updated_at REAL);
        CREATE UNIQUE INDEX idx_assignments_tracker ON assignments(parent_session_id,tracker_ref)
            WHERE tracker_ref IS NOT NULL AND status NOT IN ('done','cancelled');
        INSERT INTO assignments VALUES('old','home','task','goal','ticket','active',1,1);
    """)
    if raw_first:
        _initialize_schema(conn)
    db = SessionDB(db_path=path)
    db.close()
    _initialize_schema(conn)
    assert conn.execute("SELECT parent_assignment_id,executor_id,generation,goal FROM assignments").fetchone() == (
        None,
        None,
        0,
        "goal",
    )
    conn.execute(
        "INSERT INTO assignments(assignment_id,parent_assignment_id,parent_session_id,title,goal,tracker_ref,status,updated_at,created_at) "
        "VALUES ('child','old','home','child','work','ticket','active',1,1)"
    )
    conn.commit()
    conn.close()
    db = SessionDB(db_path=path)
    assert db._read_one("SELECT COUNT(*) FROM assignments")[0] == 2
    db.close()


def test_timer_once_and_stale_generation(main_home, monkeypatch):
    from cron.jobs import create_job, list_assignment_jobs
    from hermes_runtime.standalone.events import admit_cron, main_schedule_origin

    actor = _actor(main_home[1])
    aid = _assignment(actor, "open", title="Timed")["assignment_id"]
    child, project, message = _claim_child(actor, aid, "timer")
    monkeypatch.setattr(
        "hermes_runtime.adapters.state.main_gateway_origin",
        lambda: {"session_key": "agent:home", "origin_session_id": HOME_SESSION_ID},
    )
    job = create_job("Check later", "every 5m", assignment_id=aid, origin=main_schedule_origin())
    _settle_report(actor, project, message, "waiting")
    with AssignmentStore(actor) as store:
        assert store.get(aid)["report_id"] is None
    one = admit_cron(job, execution_id="one")
    assert one[0] and admit_cron(job, execution_id="one") == one
    with MailStore(child) as mail:
        assert [row["message_id"] for row in mail.pending()] == [one[2]]
        assert mail.delivery(set()) is None  # the previous claim has already settled
    _claim_child(actor, aid, "new", replace_generation=1)
    assert not admit_cron(job, execution_id="late")[0]
    assert not list_assignment_jobs(aid, active_only=True)
    with MailStore(child) as mail:
        assert mail.pending() == []


def test_readdress_unread_result_after_replacement(main_home):
    actor = _actor(main_home[1])
    aid = _assignment(actor, "open", title="Root")["assignment_id"]
    owner, _, _ = _claim_child(actor, aid, "first")
    cid = _assignment(owner, "open", title="Review")["assignment_id"]
    _, project, message = _claim_child(owner, cid, "review")
    mid = _settle_report(owner, project, message)
    new, _, _ = _claim_child(actor, aid, "second", replace_generation=1)
    with MailStore(owner) as old_mail, MailStore(new) as mail:
        assert not old_mail.pending()
        (row,) = mail.pending()
        assert row["event_key"] == "result:" + mid
        assert json.loads(row["origin_json"])["assignment_id"] == aid
        project_action(new, "read", subagent_id=project["subagent_id"])
        assert not mail.pending()


def test_mixed_admission_drops_only_superseded_report(main_home):
    from gateway.session_automation import mailbox_wake_disposition

    _, db = main_home
    ids = ["project-msg-" + c * 32 for c in "ab"]
    with _transaction() as conn:
        for mid, summary, state in zip(ids, ("obsolete", "fresh"), ("suppressed", "delivered"), strict=True):
            event = dict(type="async_delegation", delegation_id=mid, summary=summary, status="completed")
            conn.execute(
                "INSERT INTO async_delegations(delegation_id,origin_session,origin_ui_session_id,"
                "parent_session_id,origin_session_id,state,dispatched_at,updated_at,delivery_state,event_json) "
                "VALUES (?,?,?,?,?,'completed',1,1,?,?)",
                (mid, "home", HOME_SESSION_ID, HOME_SESSION_ID, HOME_SESSION_ID, state, json.dumps(event)),
            )
    keys = [json.dumps(["async_delegation", mid, ""]) for mid in ids]
    payload = {"local_automation_v1": {"owner": HOME_SESSION_ID, "identity": keys[0], "identities": keys}}
    event = SimpleNamespace(text="obsolete + fresh", metadata={})
    assert (
        mailbox_wake_disposition(SimpleNamespace(db=db), SimpleNamespace(session_id=HOME_SESSION_ID), payload, event)
        is None
    )
    assert "fresh" in event.text and "obsolete" not in event.text


def test_real_child_dispatch_schema_join_and_simple_close(main_home, monkeypatch):
    from gateway.session_finite import finite_turn_scope
    from run_agent import AIAgent
    from tests.tools.test_delegate_mail_live import _response

    home, db = main_home
    (home / "config.yaml").write_text(
        "terminal: {backend: local}\ndelegation: {worktree_isolation: false, max_spawn_depth: 3}\n"
        "compression: {enabled: false}\nauxiliary: {title_generation: {enabled: false}}\n"
    )
    seen = []

    def model(self, payload, *args, **kwargs):
        seen.append((self._delegate_depth, payload["messages"], payload.get("tools")))
        return _response("Evidence: H1")

    monkeypatch.setattr(AIAgent, "_interruptible_api_call", model)
    monkeypatch.setattr(AIAgent, "_interruptible_streaming_api_call", model)
    parent = AIAgent(
        model="gpt-4.1",
        provider="custom",
        base_url="http://127.0.0.1:9/v1",
        api_key="test-only",
        api_mode="chat_completions",
        session_id=HOME_SESSION_ID,
        session_db=db,
        enabled_toolsets=["delegation"],
        skip_context_files=True,
        load_soul_identity=False,
        skip_memory=True,
        quiet_mode=True,
    )
    try:
        aid = _assignment(parent, "open", title="Review", criteria="Verify marker")["assignment_id"]
        with finite_turn_scope(True):
            result = json.loads(parent._dispatch_delegate_task({"goal": "Run review", "assignment_id": aid}))
        assert "projects" in result, result
        (entry,) = result["projects"]
        assert entry["status"] == "completed", entry
        assert len(seen) == 1
        assert "Verify marker" in json.dumps(seen[0][1])
        assert "accept_report_id" in json.dumps(seen[0][2])
        assert "cronjob_manage" not in json.dumps(seen[0][2])
        mid = entry["message_id"]
        with AssignmentStore(parent) as store:
            assert store.get(aid)["report_id"] == mid
            assert store.close(aid, accept_report_id=mid, reason="verified")["status"] == "done"
    finally:
        parent.close()


def test_main_no_progress_survives_replay(main_home):
    from hermes_runtime.adapters.inbox import HomeInbox

    actor = _actor(main_home[1])
    aid = _assignment(actor, "open", title="Investigate")["assignment_id"]

    def proceed(prompt, **kwargs):
        actor._touched_assignment_ids = {aid}
        assert review_open_assignments(actor)
        return {"completed": True, "final_response": "still checking"}

    with AssignmentStore(actor) as store:
        for i in range(1, 4):
            identity = f"work-{i}"
            actor._session_db.append_message(actor.session_id, "user", identity, platform_message_id=identity)
            result = run_turn_segment(actor, proceed, identity, persist_user_platform_id=identity)
            if i < 3:
                actor._agentready_active_turn = SimpleNamespace(_taken_inputs=dict(HomeInbox().pending()))
                run_turn_segment(actor, proceed, identity, persist_user_platform_id=identity)
            assert store.get(aid)["idle_count"] == i
            assert ("no confirmed progress" in result["final_response"]) == (i == 3)
            assert len(HomeInbox().pending()) == int(i < 3)
        assert store.get(aid)["status"] == "blocked"


def test_nested_sync_join_acknowledged_from_tool_history(main_home):
    actor = _actor(main_home[1])
    aid = _assignment(actor, "open", title="Root")["assignment_id"]
    owner, _, _ = _claim_child(actor, aid, "owner")
    actor._session_db.create_session(
        owner.session_id,
        source="delegate",
        parent_session_id=actor.session_id,
        model_config={"_delegate_from": actor.session_id},
    )
    cid = _assignment(owner, "open", title="Review")["assignment_id"]
    _, project, message = _claim_child(owner, cid, "review")
    mid = _settle_report(owner, project, message)
    with MailStore(owner) as mail:
        assert len(mail.pending()) == 1
        actor._session_db.append_message(
            owner.session_id,
            "tool",
            json.dumps({"projects": [{"message_id": mid, "result": {"summary": "H1"}}]}),
            tool_name="delegate_task",
            tool_call_id="join",
        )
        mail.acknowledge_recorded()
        assert mail.pending() == []


def test_real_nested_executor_reviews_direct_child(main_home, monkeypatch):
    from gateway.session_finite import finite_turn_scope
    from run_agent import AIAgent
    from tests.tools.test_delegate_mail_live import _response

    home, db = main_home
    (home / "config.yaml").write_text(
        "terminal: {backend: local}\ndelegation: {worktree_isolation: false, max_spawn_depth: 3}\n"
        "compression: {enabled: false}\nauxiliary: {title_generation: {enabled: false}}\n"
    )
    calls = []
    replies = []

    def model(self, payload, *args, **kwargs):
        calls.append(self._delegate_depth)
        if self._delegate_depth == 2:
            return _response("Backend passed")
        messages = payload["messages"]
        replies.extend(m["content"] for m in messages if m["role"] == "tool" and m["content"] not in replies)
        if len(replies) == 0:
            return _response(args=dict(action="assignment", op="open", title="Backend", step_key="backend"))
        if len(replies) == 1:
            return _response(
                args=dict(
                    action="spawn",
                    goal="Verify backend",
                    assignment_id=json.loads(replies[0])["assignment"]["assignment_id"],
                )
            )
        if len(replies) == 2:
            entry = json.loads(replies[1])["projects"][0]
            return _response(
                args=dict(
                    action="assignment",
                    op="close",
                    assignment_id=entry["assignment_id"],
                    accept_report_id=entry["message_id"],
                    reason="passed",
                )
            )
        return _response("All verified")

    monkeypatch.setattr(AIAgent, "_interruptible_api_call", model)
    monkeypatch.setattr(AIAgent, "_interruptible_streaming_api_call", model)
    parent = AIAgent(
        model="gpt-4.1",
        provider="custom",
        base_url="http://127.0.0.1:9/v1",
        api_key="test-only",
        api_mode="chat_completions",
        session_id=HOME_SESSION_ID,
        session_db=db,
        enabled_toolsets=["delegation"],
        skip_context_files=True,
        load_soul_identity=False,
        skip_memory=True,
        quiet_mode=True,
    )
    try:
        aid = _assignment(parent, "open", title="Review", required_steps=["backend"])["assignment_id"]
        with finite_turn_scope(True):
            result = json.loads(parent._dispatch_delegate_task({"goal": "Coordinate", "assignment_id": aid}))
        assert calls == [1, 1, 2, 1, 1], (calls, replies, result)
        assert json.loads(replies[2])["assignment"]["status"] == "done"
        (entry,) = result["projects"]
        assert entry["result"]["summary"] == "All verified"
        with AssignmentStore(parent) as store:
            store.close(aid, accept_report_id=entry["message_id"], reason="verified")
    finally:
        parent.close()


def test_confirmed_result_boundary_and_single_return_escalation(main_home, monkeypatch):
    actor = _actor(main_home[1])
    aid = _assignment(actor, "open", title="Review")["assignment_id"]
    _, project, message = _claim_child(actor, aid, "qa")
    with AssignmentStore(actor) as store:
        for i in range(7):
            if i:
                message = _send_claim(actor, project, aid, "Re-evaluate")
            mid = _settle_report(actor, project, message)
            if i != 6:
                result = store.update(aid, accept_report_id=mid, reason="verified", evidence="H1" if i < 3 else "H2")
                assert result["idle_count"] == i % 3
        monkeypatch.setattr("tools.delegate_projects.recover_projects", lambda *_: [])
        kwargs = dict(subagent_id=project["subagent_id"], assignment_id=aid, report_id=mid, message="No change")
        result = project_action(actor, "send", **kwargs)
        assert result["status"] == "blocked" and aid in result["escalation"]
        assert store.get(aid)["idle_count"] == 3 and not _pending_rows(aid)
        replay = project_action(actor, "send", **kwargs)
        assert "escalation" not in replay and not _pending_rows(aid)


def test_dependency_wait_and_isolated_counter(main_home):
    actor = _actor(main_home[1])
    root = _assignment(actor, "open", title="Review", required_steps=["a", "b"])["assignment_id"]
    owner, _, _ = _claim_child(actor, root, "orchestrator")
    a, b = [_assignment(owner, "open", title=k, step_key=k)["assignment_id"] for k in ("a", "b")]
    _, pa, ma = _claim_child(owner, a, "same")
    _, pb, mb = _claim_child(owner, b, "other")
    with AssignmentStore(owner) as store:
        for i in range(3):
            if i:
                ma = _send_claim(owner, pa, a, "check again")
            mid = _settle_report(owner, pa, ma)
            store.update(a, accept_report_id=mid, reason="checked", evidence="H1")
        store.update(a, status="waiting", blocker="human", unblock="confirm")
        assert review_open_assignments(owner) is None
        mid = _settle_report(owner, pb, mb, "progress")
        assert "Assignment check" in review_open_assignments(owner)
        store.close(b, accept_report_id=mid, reason="approved")
        assert store.get(a)["idle_count"] == 2
        owner._assignment_nudges = 0
        store.update(a, status="waiting")
        assert "Assignment check" in review_open_assignments(owner)


def test_recover_committed_child_and_reject_duplicate_after_transfer(main_home, monkeypatch):
    from tools.delegate_projects import _recover_project

    _, db = main_home
    actor = _actor(db)
    aid = _assignment(actor, "open", title="Review")["assignment_id"]
    owner, _, _ = _claim_child(actor, aid, "coordinator")
    cid = _assignment(owner, "open", title="Dev")["assignment_id"]
    child, project, message = _claim_child(owner, cid, "dev")
    db.create_session(
        owner.session_id,
        source="delegate",
        parent_session_id=actor.session_id,
        model_config={"_delegate_from": actor.session_id},
    )
    db.create_session(
        child.session_id,
        source="delegate",
        parent_session_id=owner.session_id,
        model_config={"_delegate_from": owner.session_id},
    )
    mid = message["message_id"]
    db.append_message(child.session_id, "user", "Review", platform_message_id=mid)
    db.append_message(child.session_id, "assistant", "Committed H1", finish_reason="stop")
    monkeypatch.setattr("tools.delegate_project_store._owner_liveness", lambda: lambda *_: False)
    with ProjectStore(owner) as projects, MailStore(owner) as mail, AssignmentStore(owner) as assignments:
        (result,) = _recover_project(owner, projects, project)
        assert result["recovered"] and result["summary"] == "Committed H1"
        assert not _recover_project(owner, projects, project)
        assert len(mail.pending()) == 1
        assignments.update(cid, accept_report_id=mid, reason="verified", evidence="H1")
        _, replacement, current = _claim_child(owner, cid, "new-dev", replace_generation=1)
        assert assignments.get(cid)["accepted_id"] == mid
        new_mid = _settle_report(owner, replacement, current, "H2")
        assignments.update(cid, accept_report_id=new_mid, reason="verified", evidence="H2")
        before = assignments.get(cid)
        assert not projects.settle(project, message, {"status": "completed", "summary": "old", "session_id": "stale"})
        assert assignments.get(cid) == before
        assert not mail.pending()


def test_pause_cancel_subtree_and_foreign_profile(main_home, tmp_path):
    actor = _actor(main_home[1])
    with AssignmentStore(actor) as store, ProjectStore(actor) as projects:
        root = store.open(title="Root")["assignment_id"]
        child = store.open(title="Child", parent_assignment_id=root)["assignment_id"]
        sibling = store.open(title="Other")["assignment_id"]
        worker = projects.create("shared", "work", "", assignment_id=child)
        held = projects.enqueue(worker, "Held", {}, assignment_id=child)
        free = projects.enqueue(worker, "Free", {}, assignment_id=sibling)
        store.pause(root)
        claim = projects.claim(worker)
        assert claim["message_id"] == free
        projects.settle(worker, claim, {"status": "completed", "summary": "OK"})
        assert not projects.claim(worker)
        store.resume(root)
        store.pause(child)
        store.pause(root)
        store.resume(root)
        assert not projects.claim(worker)
        store.close(root, outcome="cancelled")
        assert projects.message(held)["state"] == "cancelled"
        assert projects.message(free)["state"] == "completed"
        assert store.get(sibling)["status"] == "active"
    with pytest.raises(ValueError, match="profile"):
        AssignmentStore(_actor(SimpleNamespace(db_path=tmp_path / "foreign.db")))


def test_no_report_queues_one_retry_and_blocks_once(main_home):
    actor = _actor(main_home[1])
    aid = _assignment(actor, "open", title="Release", required_steps=["missing"])["assignment_id"]
    _, project, message = _claim_child(actor, aid, "release")
    with ProjectStore(actor) as projects, AssignmentStore(actor) as store:
        for count in (0, 1, 2, 3):
            _settle_report(actor, project, message, "Nothing new")
            assert not projects.settle(project, message, {"status": "completed", "summary": "replay"})
            assert store.get(aid)["idle_count"] == count
            assert _pending_rows(aid) == int(count < 3)
            message = projects.claim(project)
        assert message is None
        assert store.get(aid)["status"] == "blocked"


def test_main_continues_in_same_owned_turn(main_home):
    from hermes_runtime.adapters.turns import run_conversation
    from hermes_runtime.adapters.inbox import HomeInbox

    actor = _actor(main_home[1])
    aid = _assignment(actor, "open", title="Investigate")["assignment_id"]
    attempts = []

    def proceed(prompt, **kwargs):
        identity = kwargs["persist_user_platform_id"]
        attempts.append(identity)
        actor._session_db.append_message(actor.session_id, "user", prompt, platform_message_id=identity)
        if len(attempts) == 1:
            actor._touched_assignment_ids = {aid}
        assert len(attempts) <= 3 and review_open_assignments(actor)
        return {"completed": True, "final_response": "still checking"}

    result = run_conversation(actor, proceed, "Proceed", persist_user_platform_id="work-1")
    assert len(set(attempts)) == 3 and "no confirmed progress" in result["final_response"]
    assert not HomeInbox().pending()


def test_superseded_child_cannot_trigger_queued_parent_wake(main_home):
    from tools.delegate_mail_work import ensure_mail_input

    actor = _actor(main_home[1])
    aid = _assignment(actor, "open", title="Coordinate")["assignment_id"]
    owner, parent, initial = _claim_child(actor, aid, "owner")
    cid = _assignment(owner, "open", title="Review")["assignment_id"]
    _, project, first = _claim_child(owner, cid, "first")
    _settle_report(actor, parent, initial, "awaiting child")
    _settle_report(owner, project, first)
    with ProjectStore(actor) as projects:
        queued = ensure_mail_input(actor, projects, parent)
        assert queued
        # The issuer resumes in another turn before this reserved wake is claimed.
        with _transaction() as conn:
            conn.execute("UPDATE delegated_project_messages SET state='running',claim_token=? WHERE message_id=?",
                         (initial["claim_token"], initial["message_id"]))
        _claim_child(owner, cid, "second", replace_generation=1)
        _settle_report(actor, parent, initial, "awaiting replacement")
        assert not projects.claim(parent)
        assert projects.message(queued)["state"] == "cancelled"


def test_replacement_fences_quiet_root_mail_and_ordinary_messages(main_home):
    actor = _actor(main_home[1])
    aid = _assignment(actor, "open", title="Coordinate")["assignment_id"]
    _, project, first = _claim_child(actor, aid, "first")
    _settle_report(actor, project, first)
    mail_action(actor, "message", project["subagent_id"], "First generation only")
    _claim_child(actor, aid, "second", replace_generation=1)
    with MailStore(actor) as mail:
        assert not mail.pending()
        assert not mail.pending(project["session_id"])
        with pytest.raises(ValueError):
            mail.send(project["subagent_id"], "Do not revive old executor")


def test_main_confirms_only_human_decision_for_nested_assignment(main_home):
    actor = _actor(main_home[1])
    aid = _assignment(actor, "open", title="Root")["assignment_id"]
    owner, _, _ = _claim_child(actor, aid, "owner")
    cid = _assignment(owner, "open", title="Approval", requires_human=True, revision="H2")["assignment_id"]
    with AssignmentStore(actor) as store, AssignmentStore(owner) as assignments:
        with pytest.raises(ValueError):
            assignments.update(cid, human_approved=True, revision="H2")

        def approve(prompt, **kwargs):
            with pytest.raises(ValueError):
                store.update(cid, human_approved=True, revision="H2", criteria="changed")
            _assignment(actor, "update", assignment_id=cid, human_approved=True, revision="H2")
            with pytest.raises(ValueError):
                store.close(cid)
            return {"completed": True}

        run_turn_segment(actor, approve, "Accept H2", persist_user_platform_id="approval")
        assert assignments.get(cid)["human_input"] == 1


def test_paused_ancestor_holds_main_timer_and_child_progress(main_home):
    from cron.jobs import create_job
    from hermes_runtime.standalone.events import admit_cron, main_schedule_origin

    actor = _actor(main_home[1])
    aid = _assignment(actor, "open", title="Root")["assignment_id"]
    cid = _assignment(actor, "open", title="Child", parent_assignment_id=aid)["assignment_id"]
    job = create_job("Check later", "every 5m", assignment_id=cid, origin=main_schedule_origin())
    with AssignmentStore(actor) as store:
        store.pause(aid)
        assert not admit_cron(job, execution_id="one")[0]
        store.resume(aid)
        assert admit_cron(job, execution_id="one")[0]


def test_mandatory_step_needs_outcome_and_wait_cannot_hide_report(main_home):
    actor = _actor(main_home[1])
    aid = _assignment(actor, "open", title="Root", required_steps=["qa"])["assignment_id"]
    cid = _assignment(actor, "open", title="QA", step_key="qa", parent_assignment_id=aid)["assignment_id"]
    with AssignmentStore(actor) as store:
        with pytest.raises(ValueError, match="result"):
            store.close(cid)
        _, project, first = _claim_child(actor, cid, "qa")
        store.update(aid, status="waiting", blocker="QA running", unblock="Check report")
        _settle_report(actor, project, first)
        actor._touched_assignment_ids = {aid}
        assert review_open_assignments(actor)


def test_controlled_attempt_after_limit_does_not_queue_another_return(main_home, monkeypatch):
    actor = _actor(main_home[1])
    monkeypatch.setattr("tools.delegate_projects.recover_projects", lambda *_: [])
    aid = _assignment(actor, "open", title="Repeat")["assignment_id"]
    _, project, first = _claim_child(actor, aid, "qa")
    with AssignmentStore(actor) as store:
        for index in range(4):
            message = _send_claim(actor, project, aid, "Re-evaluate") if index else first
            mid = _settle_report(actor, project, message)
            store.update(aid, accept_report_id=mid, reason="verified", evidence="H1")
        assert store.get(aid)["status"] == "blocked"
        message = _send_claim(actor, project, aid, "One controlled attempt")
        mid = _settle_report(actor, project, message)
        result = project_action(actor, "send", subagent_id=project["subagent_id"], assignment_id=aid,
                                report_id=mid, message="Still unchanged")
        assert result["status"] == "blocked" and "escalation" not in result
        assert not _pending_rows(aid)


def test_read_between_settle_and_async_publish_is_terminal(main_home):
    from tools.async_delegation import _persist_completion, _persist_dispatch
    from tools.delegate_projects import _enqueue_spawn

    actor = _actor(main_home[1])
    aid = _assignment(actor, "open", title="Verify")["assignment_id"]
    with ProjectStore(actor) as projects:
        entry, = _enqueue_spawn(actor, projects, [{"goal": "Check"}], {"wake": True}, aid)
        project = projects.get(entry["subagent_id"])
        claim = projects.claim(project)
        event = dict(delegation_id=claim["message_id"], parent_session_id=actor.session_id,
                     dispatched_at=claim["accepted_at"], status="completed")
        _persist_dispatch(event)
        result = {"status": "completed", "summary": "confirmed"}
        assert projects.settle(project, claim, result)
        assert project_action(actor, "read", subagent_id=entry["subagent_id"])["reports"]
        assert _persist_completion(event, result) is False
        assert not projects.receipts(entry["subagent_id"])


def test_assigned_session_cannot_run_as_unscoped_helper(main_home, monkeypatch):
    actor = _actor(main_home[1])
    aid = _assignment(actor, "open", title="Root")["assignment_id"]
    owner, _, _ = _claim_child(actor, aid, "owner")
    cid = _assignment(owner, "open", title="Private")["assignment_id"]
    _, project, _ = _claim_child(owner, cid, "first")
    monkeypatch.setattr("tools.delegate_projects.recover_projects", lambda *_: [])
    with pytest.raises(ValueError):
        project_action(owner, "send", subagent_id=project["subagent_id"], assignment_id=aid, message="Cross branch")
    assert not _pending_rows(aid)


def test_return_conflict_after_native_history_cleanup(main_home, monkeypatch):
    actor = _actor(main_home[1])
    aid = _assignment(actor, "open", title="QA")["assignment_id"]
    child, project, message = _claim_child(actor, aid, "qa")
    mid = _settle_report(actor, project, message)
    retry = _send_claim(actor, project, aid, "Review again", mid)
    db = actor._session_db
    db.create_session(child.session_id, source="delegate", parent_session_id=actor.session_id,
                      model_config={"_delegate_from": actor.session_id})
    db.append_message(child.session_id, "user", "Review again", platform_message_id=retry["message_id"])
    db.append_message(child.session_id, "assistant", "Fixed", finish_reason="stop")
    _settle_report(actor, project, retry, "Fixed")
    monkeypatch.setattr("tools.delegate_projects.recover_projects", lambda *_: [])
    kwargs = dict(subagent_id=project["subagent_id"], assignment_id=aid, report_id=mid)
    replay = project_action(actor, "send", message="Review again", **kwargs)
    assert replay["projects"][0]["message_id"] == retry["message_id"]
    with pytest.raises(ValueError):
        project_action(actor, "send", message="Conflicting return", **kwargs)


def test_pausing_running_assignment_keeps_completed_report(main_home):
    actor = _actor(main_home[1])
    aid = _assignment(actor, "open", title="Review")["assignment_id"]
    _, project, first = _claim_child(actor, aid, "review")
    with AssignmentStore(actor) as store, MailStore(actor) as mail:
        store.pause(aid)
        mid = _settle_report(actor, project, first)
        assert not mail.pending()
        store.resume(aid)
        assert store.get(aid)["report_id"] == mid
        assert len(mail.pending()) == 1
        store.close(aid, accept_report_id=mid, reason="verified")


def test_full_tree_real_dispatch_isolates_sibling_sessions(main_home, monkeypatch):
    from gateway.session_finite import finite_turn_scope
    from run_agent import AIAgent
    from tests.tools.test_delegate_mail_live import _response

    home, db = main_home
    (home / "config.yaml").write_text(
        "terminal: {backend: local}\ndelegation: {worktree_isolation: false, max_spawn_depth: 3}\n"
        "compression: {enabled: false}\nauxiliary: {title_generation: {enabled: false}}\n"
    )
    stages = {"root": ["dev", "review", "qa"], "dev": ["backend", "frontend"]}
    contexts = {}
    identities = {}

    def model(self, payload, *args, **kwargs):
        with AssignmentStore(self) as store:
            name = store.get(self._assignment_id)["title"]
        messages = payload["messages"]
        contexts.setdefault(name, json.dumps(messages))
        identities[name] = self.session_id
        replies = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
        index, phase = divmod(len(replies), 3)
        if index == len(stages.get(name, [])):
            return _response("Verified " + name)
        key = stages[name][index]
        if phase == 0:
            return _response(args=dict(action="assignment", op="open", title=key, step_key=key,
                                       required_steps=stages.get(key, [])))
        if phase == 1:
            return _response(args=dict(action="spawn", goal="marker-" + key,
                                       assignment_id=replies[-1]["assignment"]["assignment_id"]))
        entry, = replies[-1]["projects"]
        return _response(args=dict(action="assignment", op="close", assignment_id=entry["assignment_id"],
                                   accept_report_id=entry["message_id"], reason="Verified evidence"))

    monkeypatch.setattr(AIAgent, "_interruptible_api_call", model)
    monkeypatch.setattr(AIAgent, "_interruptible_streaming_api_call", model)
    main = AIAgent(model="gpt-4.1", provider="custom", base_url="http://127.0.0.1:9/v1", api_key="fixture",
                   api_mode="chat_completions", session_id=HOME_SESSION_ID, session_db=db,
                   enabled_toolsets=["delegation"], skip_context_files=True, load_soul_identity=False,
                   skip_memory=True, quiet_mode=True)
    try:
        aid = _assignment(main, "open", title="root", required_steps=stages["root"])["assignment_id"]
        with finite_turn_scope(True):
            result = json.loads(main._dispatch_delegate_task({"goal": "marker-root", "assignment_id": aid}))
        entry, = result["projects"]
        assert entry["result"]["summary"] == "Verified root", result
        assert len(set(identities.values())) == 6
        for siblings in stages.values():
            for child in siblings:
                assert "marker-" + child in contexts[child]
                assert all("marker-" + other not in contexts[child] for other in siblings if child != other)
        with AssignmentStore(main) as store:
            store.close(aid, accept_report_id=entry["message_id"], reason="verified")
        assert db._read_one("SELECT COUNT(*) FROM assignments WHERE status='done'")[0] == 6
    finally:
        main.close()


def test_blocked_episode_cannot_be_closed_by_replaying_old_evidence(main_home):
    actor = _actor(main_home[1])
    aid = _assignment(actor, "open", title="Review")["assignment_id"]
    _, project, first = _claim_child(actor, aid, "qa")
    with AssignmentStore(actor) as store:
        for index in range(5):
            message = _send_claim(actor, project, aid, "Re-evaluate") if index else first
            mid = _settle_report(actor, project, message)
            decision = store.update(aid, accept_report_id=mid, reason="verified", evidence="H1", **(
                {"status": "done"} if index == 4 else {}))
            if index >= 3:
                assert decision["status"] == "blocked"
                assert bool(decision.get("escalation")) == (index == 3)
        fresh = _send_claim(actor, project, aid, "H2")
        mid = _settle_report(actor, project, fresh, "H2")
        assert store.close(aid, accept_report_id=mid, reason="Verified H2", evidence="H2")["status"] == "done"


def test_revision_and_decision_cannot_cross_in_single_update(main_home):
    actor = _actor(main_home[1])
    aid = _assignment(actor, "open", title="Review", revision="H1")["assignment_id"]
    _, project, first = _claim_child(actor, aid, "qa")
    mid = _settle_report(actor, project, first)
    with AssignmentStore(actor) as store:
        before = store.get(aid)
        with pytest.raises(ValueError):
            store.update(aid, revision="H2", accept_report_id=mid, reason="claim for H2")
        assert store.get(aid) == before


def test_recovery_of_unpublished_async_result_uses_current_assignment(main_home, monkeypatch):
    from hermes_runtime.adapters.project_mail import _prepare
    from tools.delegate_project_recovery import publish_recovery_wakeups
    from tools.delegate_projects import _enqueue_spawn

    _, db = main_home
    actor = _actor(db)
    aid = _assignment(actor, "open", title="Root")["assignment_id"]
    with ProjectStore(actor) as projects:
        entry, = _enqueue_spawn(actor, projects, [{"goal": "Check"}], {"wake": True, "session_key": "home"}, aid)
        project = projects.get(entry["subagent_id"])
        claim = projects.claim(project)
        assert projects.settle(project, claim, {"status": "completed", "summary": "done"})
        assert publish_recovery_wakeups() == 1
        event = json.loads(db._read_one("SELECT event_json FROM async_delegations WHERE delegation_id "
                                        "LIKE 'project-recovery-%'")[0])
        monkeypatch.setattr("hermes_runtime.adapters.project_mail._project_owner", lambda *_: actor)
        runner = SimpleNamespace(_session_db=db)
        assert _prepare(runner, event, HOME_SESSION_ID) == (True, actor, project["subagent_id"])
        _claim_child(actor, aid, "other", replace_generation=1)
        assert _prepare(runner, event, HOME_SESSION_ID) == (True, None, None)
        assert not publish_recovery_wakeups()


def test_sibling_acl_and_same_project_key(main_home, monkeypatch):
    from agent.inline_tool_executors import _session_search

    monkeypatch.setattr("tools.delegate_tool._get_max_spawn_depth", lambda: 3)
    main = _actor(main_home[1])
    aid = _assignment(main, "open", title="Root")["assignment_id"]
    owner, _, _ = _claim_child(main, aid, "owner")
    left = _assignment(owner, "open", title="Dev")["assignment_id"]
    right = _assignment(owner, "open", title="QA")["assignment_id"]
    dev, dev_project, _ = _claim_child(owner, left, "worker")
    qa, qa_project, _ = _claim_child(owner, right, "worker")
    assert dev.session_id != qa.session_id
    for actor, sibling in ((dev, qa_project), (qa, dev_project)):
        assert sibling["session_id"] not in json.dumps(mail_action(actor, "peers"))
        assert sibling["session_id"] not in json.dumps(project_action(actor, "list"))
        assert "error" in json.loads(_session_search(actor, {"session_id": sibling["session_id"]}, None))
        with pytest.raises(ValueError):
            mail_action(actor, "message", sibling["subagent_id"], "Wrong branch")
        for action in ("read", "send", "stop", "archive"):
            with pytest.raises(ValueError):
                project_action(actor, action, subagent_id=sibling["subagent_id"], message="Wrong branch")
    with ProjectStore(dev) as projects:
        helper = projects.create("helper", "help", None, assignment_id=left)
    assistant = _actor(main._session_db, helper["session_id"], _assignment_helper=True, _delegate_depth=3)
    assert qa.session_id not in json.dumps(mail_action(assistant, "peers"))
    assert "error" in json.loads(_session_search(assistant, {"session_id": qa.session_id}, None))


def test_recurring_timer_allows_result_from_woken_branch(main_home, monkeypatch):
    from cron.jobs import create_job
    from hermes_runtime.standalone.events import admit_cron, main_schedule_origin
    from tools.delegate_mail_work import ensure_mail_input, stage_mail_input

    actor = _actor(main_home[1])
    aid = _assignment(actor, "open", title="Timed")["assignment_id"]
    child, project, message = _claim_child(actor, aid, "timer")
    monkeypatch.setattr("hermes_runtime.adapters.state.main_gateway_origin",
                        lambda: {"session_key": "agent:home", "origin_session_id": HOME_SESSION_ID})
    job = create_job("Check later", "every 5m", assignment_id=aid, origin=main_schedule_origin())
    _settle_report(actor, project, message, "waiting")
    with ProjectStore(actor) as projects, AssignmentStore(actor) as store:
        for i, answer in enumerate(("NO_REPLY", "Confirmed H2")):
            admitted = admit_cron(job, execution_id=str(i))
            queued = ensure_mail_input(actor, projects, project, mail_id=admitted[2])
            claim = projects.claim(project)
            assert queued == claim["message_id"]
            child._assignment_claim, child._delegation_id = claim["claim_token"], queued
            text, metadata = stage_mail_input(child, claim, [])
            assert "Check later" in text
            if not projects.session_exists(child.session_id):
                actor._session_db.create_session(child.session_id, source="delegate", parent_session_id=actor.session_id,
                                                 model_config={"_delegate_from": actor.session_id})
            actor._session_db.append_message(child.session_id, "user", text, platform_message_id=queued,
                                             display_kind="agent_message", display_metadata=metadata)
            actor._session_db.append_message(child.session_id, "assistant", answer, finish_reason="stop")
            _settle_report(actor, project, claim, answer)
            assert store.get(aid)["idle_count"] == 0
            assert store.get(aid)["report_id"] == (queued if i else None)
        assert store.close(aid, accept_report_id=queued, reason="verified")["status"] == "done"


@pytest.mark.parametrize("platform", ["agentready", "telegram"])
def test_human_approval_from_gateway_message(main_home, platform):
    from gateway.config import Platform
    from gateway.platforms.event import MessageEvent
    from gateway.session import SessionSource
    from hermes_runtime.adapters.gateway import prepare_event
    from hermes_runtime.adapters.main_transport import register_platform

    register_platform()
    actor = _actor(main_home[1])
    aid = _assignment(actor, "open", title="Release", requires_human=True, revision="H2")["assignment_id"]
    _block(actor, aid)
    source = SessionSource(platform=Platform(platform), chat_id="42", user_id="42")
    event = MessageEvent(text="Approve H2", source=source, message_id="admission-42")
    prepare_event(event, source)

    def approve(prompt, **kwargs):
        saved = _assignment(actor, "update", assignment_id=aid, human_approved=True, revision="H2")
        assert saved["human_input"] == 1
        assert _assignment(actor, "close", assignment_id=aid, result="H2")["status"] == "done"
        return {"completed": True}

    run_turn_segment(actor, approve, event.text, persist_user_platform_id=event.message_id,
                     turn_author={"is_bot": False})
    assert not actor._assignment_human


@pytest.mark.parametrize("source", ["assignment", "workspace", "sandbox", "cron", "async", "bot", "hidden",
                                    "internal", "missing-id", "media", "panel-internal"])
def test_internal_turn_cannot_confirm_assignment(main_home, source):
    from hermes_runtime.events import event_prompt

    actor = _actor(main_home[1])
    aid = _assignment(actor, "open", title="Release", requires_human=True, revision="H2")["assignment_id"]
    kwargs = {"persist_user_platform_id": "42"}
    prompt = event_prompt("Approve", source, "panel:42", {"internal": False})
    if source in {"bot", "hidden", "missing-id", "internal"}:
        prompt = event_prompt("Approve", "telegram", "telegram:42", {"internal": source == "internal"})
        if source == "bot":
            kwargs["turn_author"] = {"is_bot": True}
        if source == "hidden":
            kwargs["persist_user_display_kind"] = "hidden"
        if source == "missing-id":
            kwargs.clear()
    elif source == "async":
        prompt = "[ASYNC DELEGATION RESULT] Approve"
    elif source == "media":
        prompt = [{"type": "text", "text": prompt}]
    elif source == "panel-internal":
        prompt = event_prompt("Approve", "agentready", "panel:42", {"internal": True})

    def reject(prompt, **kwargs):
        with AssignmentStore(actor) as store:
            with pytest.raises(ValueError, match="Human confirmation requires a user turn"):
                store.update(aid, human_approved=True, revision="H2")
            assert store.get(aid)["human_input"] is None
        return {"completed": True}

    run_turn_segment(actor, reject, prompt, **kwargs)


def test_human_approval_scoped_to_inbox_batch(main_home):
    from gateway.config import Platform
    from gateway.platforms.event import MessageEvent
    from gateway.session import SessionSource
    from hermes_runtime.adapters.gateway import prepare_event
    from hermes_runtime.adapters.turns import after_tool_group, forward_to_active_turn, run_conversation
    from hermes_runtime.events import event_prompt

    actor = _actor(main_home[1])
    aid = _assignment(actor, "open", title="Release", requires_human=True, revision="H2")["assignment_id"]
    states = []

    def step(prompt, **kwargs):
        states.append(actor._assignment_human)
        if len(states) == 1:
            assert forward_to_active_turn(event_prompt("Check", "assignment", "wake", {}))
            assert forward_to_active_turn(event_prompt("Approve", "agentready", "panel:42", {}))
        elif len(states) == 2:
            _assignment(actor, "update", assignment_id=aid, human_approved=True, revision="H2")
            source = SessionSource(platform=Platform.TELEGRAM, chat_id="42", user_id="42", is_bot=True)
            event = MessageEvent(text="Approve", source=source, message_id="bot")
            prepare_event(event, source)
            assert forward_to_active_turn(event.text)
            after_tool_group(actor, [])
            assert not actor._assignment_human
            assert forward_to_active_turn(event_prompt("Check", "workspace", "notice", {}))
        return {"completed": True, "messages": []}

    run_conversation(actor, step, event_prompt("Check", "cron", "tick", {}),
                     persist_user_platform_id="tick", persist_user_display_kind="hidden", turn_author={"is_bot": True})
    assert states == [False, True, False]
    assert not actor._assignment_human
