"""Native coordination mail and worker reports respect their Project Goal's lifecycle."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from hermes_runtime.adapters import goal_turn
from hermes_runtime.sessions import HOME_SESSION_ID
from tests.hermes_runtime.test_child_goals import _child_actor, _offline_delegation_config
from tests.hermes_runtime.test_main_cron_wake import owner as gateway_owner
from tests.hermes_runtime.test_panel_assignments import _call_panel, _dispatch, _worker
from tests.hermes_runtime.test_panel_main_bootstrap import resume, runtime
from tests.hermes_runtime.test_project_goal import _actor, _agent, _consume, _goal, _models, _open, _snapshot, _wake
from tests.tools.test_delegate_mail_live import _response
from tools.delegate_mail import mail_action, publish_pending_mail
from tools.delegate_mail_store import MailStore
from tools.delegate_mail_work import MailboxDeferred, ensure_mail_input, stage_mail_input
from tools.delegate_project_goal import read_goal
from tools.delegate_project_store import ProjectStore, project_input_goal_id

pytest_plugins = ['tests.hermes_runtime.test_main_schedule_tools', 'tests.hermes_runtime.test_shared_profile_host']


def _mail_row(db, identity):
    return db._read_one('SELECT * FROM delegation_mail WHERE message_id=?', (identity,))


def _delivery(store, worker, db, expected, *, goal_id=None):
    claimed = store.claim(worker)
    assert project_input_goal_id(claimed) == goal_id
    receiver = SimpleNamespace(session_id=worker['session_id'], _session_db=db, _project_input_goal_id=goal_id)
    content, metadata = stage_mail_input(receiver, claimed, [])
    assert metadata['agent_message_ids'] == [expected]
    db.append_message(receiver.session_id, 'user', content, platform_message_id=claimed['message_id'],
                      display_kind='agent_message', display_metadata=metadata)
    with MailStore(receiver) as mail:
        mail.acknowledge_recorded()
    store.settle(worker, claimed, {'status': 'completed'})
    assert _mail_row(db, expected)['delivered_at'] is not None
    return metadata


def _assert_stale_wake(actor, db, identity):
    saved = db._read_one('SELECT event_json FROM async_delegations WHERE delegation_id=?', (identity,))
    early = json.loads(saved['event_json'])
    token = goal_turn.admitted_input.set({'admission_id': 'mail-wake-admission', 'payload': {
        'local_automation_v1': {'identity': json.dumps(['async_delegation', identity, ''])},
    }})
    try:
        proceed = Mock(side_effect=AssertionError('Stale mail must not call the model'))
        result = goal_turn.run_segment(actor, SimpleNamespace(), proceed, early['summary'])
        assert result['completed'] and result['_notification_reply_muted']
        proceed.assert_not_called()
    finally:
        goal_turn.admitted_input.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize('already_claimed', [False, True])
async def test_queued_mail_is_held_during_pause_and_resumes_with_original_delivery(main_home, monkeypatch, already_claimed):
    home, db = main_home
    main = _actor(db)
    paused = _open(main, 'Held task', slot=1)
    neighbor = _open(main, 'Separate task', slot=2)
    with ProjectStore(main) as projects:
        worker = _worker(projects, db, 'shared worker', paused)
        _dispatch(projects, db, worker, paused, 'First accepted work')
        _dispatch(projects, db, worker, neighbor, 'Most recent, unrelated work')

    # The gateway has admitted an old route whose last known owner was another Goal.
    monkeypatch.setattr(MailStore, 'routing_origin', lambda *_: {'wake': True, 'goal_project_id': neighbor})
    main._agentready_active_turn.goal_segment.touch(paused)
    first = mail_action(main, 'message', worker['subagent_id'], 'Hold for the exact task', 'first')['message_id']
    receiver = SimpleNamespace(session_id=worker['session_id'], _session_db=db)
    with MailStore(receiver) as inbox:
        original_delivery = inbox.delivery(set())['message_id']
    original_hash = _mail_row(db, first)['content_hash']
    if already_claimed:
        with ProjectStore(main) as projects:
            ensure_mail_input(main, projects, worker)
            early_claim = projects.claim(worker)
            assert project_input_goal_id(early_claim) == paused

    _, connection = runtime(home, db, monkeypatch)
    await resume(connection)
    await _call_panel(connection, 'control', project_id=paused, action='pause')
    _assert_stale_wake(main, db, first)
    if already_claimed:
        with pytest.raises(MailboxDeferred):
            stage_mail_input(receiver, early_claim, [])
        with ProjectStore(main) as projects:
            projects.release(early_claim)
    with ProjectStore(main) as projects:
        ensure_mail_input(main, projects, worker)
        assert projects.claim(worker) is None

    # Paused work on the same recipient cannot hold either a neighboring Goal or
    # a legacy conversation whose copied route mentions the paused Goal.
    main._agentready_active_turn.goal_segment.touch(neighbor)
    other = mail_action(main, 'message', worker['subagent_id'], 'Neighbor still works', 'other')['message_id']
    copy_of_route = SimpleNamespace(session_id=main.session_id, _session_db=db)
    monkeypatch.setattr(MailStore, 'routing_origin', lambda *_: {'wake': False, 'goal_project_id': paused})
    legacy = mail_action(copy_of_route, 'message', worker['subagent_id'], 'Unscoped mail', 'legacy')['message_id']
    with ProjectStore(main) as projects:
        ensure_mail_input(main, projects, worker)
        _delivery(projects, worker, db, other, goal_id=neighbor)
        ensure_mail_input(main, projects, worker)
        _delivery(projects, worker, db, legacy)
        assert projects.claim(worker) is None
    assert _mail_row(db, first)['delivered_at'] is None

    wakes = Mock()
    monkeypatch.setattr('hermes_runtime.standalone.events._admit_scheduled_prompt', wakes)
    await _call_panel(connection, 'control', project_id=paused, action='resume')
    assert publish_pending_mail() == 0  # The original native event cannot be reinserted.
    with ProjectStore(main) as projects:
        wake = read_goal(projects, paused)['wake_id']
        assert wake and wakes.call_args.args[1:] == (wake, {'project_id': paused})
        ensure_mail_input(main, projects, worker)
        assert _delivery(projects, worker, db, first, goal_id=paused)['agent_mail_delivery_id'] == original_delivery
        assert projects.claim(worker) is None
    recorded = _mail_row(db, first)
    assert (recorded['delivery_id'], recorded['content_hash'], recorded['content']) == (original_delivery, original_hash, '')


@pytest.mark.asyncio
async def test_cancelled_goal_mail_never_reopens_an_existing_or_new_wake(main_home, monkeypatch):
    home, db = main_home
    main = _actor(db)
    goal = _open(main, 'Cancelled task')
    with ProjectStore(main) as projects:
        worker = _worker(projects, db, 'worker', goal)
    monkeypatch.setattr(MailStore, 'routing_origin', lambda *_: {'wake': True})
    first = mail_action(main, 'message', worker['subagent_id'], 'Sent before cancel', 'first')['message_id']
    with ProjectStore(main) as projects:
        ensure_mail_input(main, projects, worker)
    _, connection = runtime(home, db, monkeypatch)
    await resume(connection)
    await _call_panel(connection, 'control', project_id=goal, action='cancel')
    _assert_stale_wake(main, db, first)

    late = mail_action(main, 'message', worker['subagent_id'], 'Sent by a late worker', 'late')['message_id']
    assert publish_pending_mail() == 0
    assert db._read_one('SELECT 1 FROM async_delegations WHERE delegation_id=?', (late,)) is None
    with ProjectStore(main) as projects:
        ensure_mail_input(main, projects, worker)
        assert projects.claim(worker) is None
    receiver = SimpleNamespace(session_id=worker['session_id'], _session_db=db)
    with MailStore(receiver) as inbox:
        assert inbox.pending() == []
    assert _mail_row(db, first)['delivered_at'] is None


@pytest.mark.asyncio
async def test_resumed_mail_wake_is_retired_when_independent_turn_delivers_reserved_id(main_home, monkeypatch):
    from tools.delegate_project_recovery import publish_recovery_wakeups

    home, db = main_home
    main = _actor(db)
    goal = _open(main, 'Resume only if mail is pending')
    monkeypatch.setattr('tools.delegate_projects._origin', lambda: {'wake': True})
    monkeypatch.setattr(MailStore, 'routing_origin', lambda *_: {'wake': True})
    monkeypatch.setattr('tools.delegate_project_recovery._owner_liveness', lambda: lambda *_: False)
    with ProjectStore(main) as projects:
        worker = _worker(projects, db, 'worker', goal)
        receipt = mail_action(main, 'message', worker['subagent_id'], 'Deliver this once', 'once')['message_id']
        ensure_mail_input(main, projects, worker)
        old_wake = projects.claim(worker)
        receiver = SimpleNamespace(session_id=worker['session_id'], _session_db=db)
        _, metadata = stage_mail_input(receiver, old_wake, [])
        reserved = old_wake['message_id']
        assert metadata['agent_mail_delivery_id'] == reserved
        projects.release(old_wake)
    assert publish_recovery_wakeups() == 1
    recovery = db._read_one("SELECT delegation_id FROM async_delegations WHERE delegation_id LIKE 'project-recovery-%'")[0]

    _, connection = runtime(home, db, monkeypatch)
    await resume(connection)
    await _call_panel(connection, 'control', project_id=goal, action='pause')
    with ProjectStore(main) as projects:
        independent = projects.enqueue(worker, 'Independent task', {'wake': False})
        active = projects.claim(worker)
        assert active['message_id'] == independent
    await _call_panel(connection, 'control', project_id=goal, action='resume')

    with MailStore(receiver) as inbox:
        delivered = inbox.delivery(set())
        assert delivered['message_id'] == reserved
        assert delivered['display_metadata'] == {'agent_message_ids': [receipt]}
        db.append_message(receiver.session_id, 'user', delivered['content'], platform_message_id=reserved,
                          display_kind=delivered['display_kind'], display_metadata=delivered['display_metadata'])
        inbox.acknowledge_recorded()
    assert _mail_row(db, receipt)['delivered_at'] is not None
    with pytest.raises(MailboxDeferred):
        stage_mail_input(receiver, old_wake, [])
    _assert_stale_wake(main, db, recovery)
    with ProjectStore(main) as projects:
        projects.settle(worker, active, {'status': 'completed'})
        assert publish_recovery_wakeups() == 0
        ensure_mail_input(main, projects, worker)
        assert projects.claim(worker) is None
        retired = projects.message(reserved)
        assert retired['state'] == 'cancelled' and retired['published'] and retired['result_json'] is None


def test_mail_recovery_keeps_admitted_stage_and_pending_descendant(main_home):
    _, db = main_home
    main = _actor(db)
    goal = _open(main, 'Deliver through the coordinator')
    with ProjectStore(main) as projects:
        coordinator = _worker(projects, db, 'coordinator', goal)
    db.patch_session_model_config(coordinator['session_id'], {'_delegate_from': main.session_id})
    receiver = SimpleNamespace(session_id=coordinator['session_id'], _session_db=db)
    with ProjectStore(receiver) as projects:
        leaf = _worker(projects, db, 'leaf', goal)
    db.patch_session_model_config(leaf['session_id'], {'_delegate_from': receiver.session_id})
    receipt = mail_action(main, 'message', leaf['subagent_id'], 'For the leaf', 'leaf')['message_id']
    with ProjectStore(main) as projects:
        ensure_mail_input(main, projects, coordinator)
        wake = projects.claim(coordinator)
        assert stage_mail_input(receiver, wake, []) == (wake['content'], None)
        assert _mail_row(db, receipt)['delivered_at'] is None
    with ProjectStore(receiver) as projects:
        ensure_mail_input(receiver, projects, leaf)
        wake = projects.claim(leaf)
        target = SimpleNamespace(session_id=leaf['session_id'], _session_db=db)
        content, metadata = stage_mail_input(target, wake, [])
        db.append_message(target.session_id, 'user', content, platform_message_id=wake['message_id'],
                          display_kind='agent_message', display_metadata=metadata)
        with MailStore(target) as mail:
            mail.acknowledge_recorded()
        projects.release(wake)
        assert projects.claim(leaf)['message_id'] == wake['message_id']


BLOCKED_CHILD_NEXT_STEP = "Review the saved report and record the outstanding approval separately."


@pytest.fixture
def blocked_child_assignment(main_home):
    return _assignment_with_child(main_home[1])


def _assignment_with_child(db):
    main = _actor(db)
    root = _open(main, "Review the finished work and collect its approval")
    with ProjectStore(main) as store:
        coordinator = store.create("coordinator", "Coordinate the review", "")
    owner = _child_actor(db, coordinator, root)
    db.create_session(owner.session_id, source="delegate", parent_session_id=HOME_SESSION_ID)
    child = _open(owner, "Confirm the external approval")
    return main, root, coordinator, owner, child


def _block(owner, child):
    return _goal(owner, "block", project_id=child, blocker="Awaiting the user's authorization",
                 unblock="The user grants access", notify=True)


def _archive_executor_with_saved_wake(owner, child):
    from tools.delegate_project_goal import mutate_goal
    from tools.delegate_project_store import _transaction

    def schedule(goal):
        goal.update(status="ready", wake_id=f"{child}:1", wake_step="Verify the saved spec")
        return goal

    with ProjectStore(owner) as store:
        worker = store.create("spec", "Write the spec", "")
        store.enqueue(worker, "Write the spec", {"goal_project_id": child})
        assert store.settle(worker, store.claim(worker), {"status": "completed", "summary": "Spec written."})
        mutate_goal(store, child, schedule)
        # Replay an orphaned wake written by versions that allowed this archive.
        with _transaction() as conn:
            conn.execute("UPDATE delegated_projects SET archived=1,paused=1 WHERE subagent_id=?",
                         (worker["subagent_id"],))


def _save_running_step(main, root, *, stale=False):
    from tools.delegate_project_goal import add_evidence, mutate_goal

    def save(goal):
        add_evidence(goal, "project-msg-saved", "worker report", "Review evidence saved before recovery.")
        goal.update(status="running", checked_revision=goal["revision"], next_step=BLOCKED_CHILD_NEXT_STEP,
                    step_revision=0 if stale else goal["revision"])
        return goal

    with ProjectStore(main) as store:
        mutate_goal(store, root, save)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["explicit", "stranded", "archived_executor", "active_sibling"])
async def test_native_report_wakes_parent_once(
    main_home, blocked_child_assignment, monkeypatch, case,
):
    from hermes_runtime.adapters.state import main_gateway_origin
    from tools.delegate_projects import _publish_completed

    home, db = main_home
    main, root, coordinator, owner, child = blocked_child_assignment
    monkeypatch.setattr("agent.prompt_builder._probe_remote_backend", lambda *_: "Linux Docker fixture")
    monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")
    runner, authority = await gateway_owner(home, db, monkeypatch, "blocked-child-report")
    explicit_block = case in {"explicit", "active_sibling"}
    if case == "archived_executor":
        _archive_executor_with_saved_wake(owner, child)
    if case == "active_sibling":
        stage = _open(owner, "Complete the independent review", slot=2)
        with ProjectStore(owner) as store:
            worker = store.create("reviewer", "Review the separate change", "")
            store.enqueue(worker, "Review the separate change", {"goal_project_id": stage})
    with ProjectStore(main) as store:
        message_id = store.enqueue(coordinator, "Return the review findings",
                                   {**main_gateway_origin(), "goal_project_id": root, "wake": True})
        message = store.claim(coordinator)
        owner._project_goal_segment.input_id = message_id
        if explicit_block:
            _block(owner, child)
        receipt = {"status": "completed", "summary": "QA has started. Approval is outstanding."}
        assert store.settle(coordinator, message, receipt)
        assert not receipt.get("goal_continuing")
        _publish_completed(store, coordinator, store.message(message_id), receipt)

    def verify(goals):
        report = goals[root]["evidence"][message_id]
        assert report["kind"] == "worker report"
        assert "Approval is outstanding" in report["value"]
        if explicit_block:
            assert "Awaiting the user's authorization" in report["value"]
            assert "The user grants access" in report["value"]
        return {root: goal_turn._GoalJudgment(missing_evidence="The approval receipt", next_step=BLOCKED_CHILD_NEXT_STEP)}

    response = "Approval is still needed. I’ll check the recorded decision."
    model = Mock(return_value=_response(response))
    _models(monkeypatch, model, verify)
    outputs = []

    async def execute(event, *_args):
        agent = _agent(db)
        try:
            result = await asyncio.to_thread(agent.run_conversation, event.text)
            outputs.append(result["final_response"])
            return result["final_response"]
        finally:
            agent.close()

    monkeypatch.setattr(runner, "_handle_message_with_agent", execute)
    await _consume(runner, authority, home, _wake(db, message_id))
    saved = _snapshot(main, root)
    assert saved["next_step"] == BLOCKED_CHILD_NEXT_STEP and message_id in saved["evidence"]
    if case == "active_sibling":
        assert saved["status"] == "running" and saved["wake_id"] is None
        assert outputs == [response]
    else:
        assert saved["status"] == "ready" and saved["wake_id"]
        await _consume(runner, authority, home, _wake(db, "main-goal-"))
        assert outputs == [response, ""]
        assert _snapshot(main, root)["status"] == "pending"
    goal_turn.recover()
    assert db._read_one(
        "SELECT 1 FROM delegation_mail WHERE json_extract(origin_json,'$.child_goal_event.project_id')=?",
        (child,),
    ) is None
    expected_status = {"explicit": "blocked", "active_sibling": "blocked",
                       "stranded": "pending", "archived_executor": "ready"}
    assert _snapshot(owner, child)["status"] == expected_status[case]


@pytest.mark.parametrize("condition", [
    "stalled", "archived executor", "active child", "paused child", "queued dispatch", "stale step",
])
def test_recovery_uses_only_a_verified_parent_step(blocked_child_assignment, monkeypatch, condition):
    from hermes_runtime.adapters.inbox import HomeInbox

    main, root, coordinator, owner, child = blocked_child_assignment
    if condition == "archived executor":
        _archive_executor_with_saved_wake(owner, child)
    else:
        _block(owner, child)
    if condition == "active child":
        active = _open(owner, "Complete the other review stage", slot=2)
        with ProjectStore(owner) as store:
            worker = store.create("reviewer", "Complete the other review stage", "")
            store.enqueue(worker, "Review the changes", {"goal_project_id": active})
    if condition == "paused child":
        paused = _open(owner, "Wait for the separate stage to be resumed", slot=2)
        _goal(owner, "pause", project_id=paused)
    monkeypatch.setattr("hermes_runtime.adapters.state.main_gateway_origin", dict)

    if condition == "queued dispatch":
        with ProjectStore(main) as store:
            store.enqueue(coordinator, "Finish the other review stage", {"goal_project_id": root, "wake": True})
    _save_running_step(main, root, stale=condition == "stale step")
    before = _snapshot(main, root)
    goal_turn.recover()
    after = _snapshot(main, root)
    inbox = HomeInbox()
    if condition != "stalled":
        assert after == before and inbox.pending() == []
    else:
        assert after["status"] == "ready" and after["wake_id"]
        [saved] = inbox.pending()
        assert BLOCKED_CHILD_NEXT_STEP in saved[1]
        goal_turn.recover()
        assert inbox.pending() == [saved]
    assert _snapshot(owner, child)["status"] == ("ready" if condition == "archived executor" else "blocked")


@pytest.mark.asyncio
async def test_shared_gateway_replays_stalled_goal_without_a_viewer(shared_homes, monkeypatch):
    from queue import Queue

    import hermes_state
    from gateway.config import GatewayConfig
    from gateway.run import GatewayRunner
    from gateway.run_runtime import _build_profile_authority
    from gateway.session_authorities import SessionAuthorities, owner_scope
    from tools.process_registry import process_registry

    root, homes = shared_homes
    monkeypatch.setattr(hermes_state, "DEFAULT_DB_PATH", hermes_state._IMPORT_DEFAULT_DB_PATH)
    monkeypatch.setattr(process_registry, "completion_queue", Queue())
    runner = GatewayRunner(GatewayConfig(multiplex_profiles=True, sessions_dir=root / "sessions"))
    runner._primary_profile_name = "default"
    runner._served_profile_homes = homes
    runner.session_authorities = SessionAuthorities(root, multiplexed=True)
    runner.session_runtime_descriptor = {"instance_id": "shared-goal-recovery"}
    try:
        alpha = await _build_profile_authority(runner, "alpha", homes["alpha"], register=False)
        bravo = await _build_profile_authority(runner, "bravo", homes["bravo"], register=False)
        with owner_scope(alpha):
            main, assignment, _, owner, child = _assignment_with_child(alpha.db)
            _block(owner, child)
            _save_running_step(main, assignment)

        await asyncio.to_thread(runner._sweep_orphaned_completion_ledgers)
        with owner_scope(alpha):
            saved = _snapshot(main, assignment)
            assert saved["status"] == "ready" and saved["wake_id"]
            assert _snapshot(owner, child)["status"] == "blocked"
        wake = _wake(alpha.db, "main-goal-")
        assert wake["goal_project_id"] == assignment and wake["session_key"] == "agent:alpha:agentready:home"
        assert f"Saved next step: {BLOCKED_CHILD_NEXT_STEP}" in wake["summary"]
        assert not bravo.db._read_all("SELECT 1 FROM async_delegations")

        await asyncio.to_thread(runner._sweep_orphaned_completion_ledgers)
        assert _wake(alpha.db, "main-goal-") == wake
        assert sum(e["delegation_id"] == wake["delegation_id"] for e in process_registry.completion_queue.queue) == 1
    finally:
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_wake_dedup_restart_and_root_ack_does_not_satisfy_subagent_mail(main_home, monkeypatch):
    from queue import Queue

    from gateway.run import _format_gateway_process_notification
    from hermes_runtime.adapters.state import main_gateway_origin
    from hermes_state_runtime import list_session_admissions
    from tools.delegate_child_goals import publish_child_event
    from tools.delegate_project_goal import mutate_goal
    from tools.delegate_project_recovery import publish_recovery_wakeups
    from tools.delegate_project_store import _transaction
    from tools.process_registry import process_registry

    home, db = main_home
    _offline_delegation_config(home)
    monkeypatch.setattr("agent.prompt_builder._probe_remote_backend", lambda *_: "Linux Docker fixture")
    monkeypatch.setattr(process_registry, "completion_queue", Queue())
    runner, authority = await gateway_owner(home, db, monkeypatch, "dedup-root-ack")
    _main, _root, coordinator, owner, child = _assignment_with_child(db)
    owner._delegate_depth = 1
    db.patch_session_model_config(coordinator["session_id"], {"_delegate_from": HOME_SESSION_ID})
    with ProjectStore(owner) as store:
        worker = _worker(store, db, "worker", child)
        other = _worker(store, db, "other", child)
        store.enqueue(worker, "Initial step", {"goal_project_id": child})
        assert store.settle(worker, store.claim(worker), {"status": "completed", "summary": "Initial finding"})
        wake_id = f"{child}:1"
        def set_ready(goal):
            goal.update(status="ready", checked_revision=goal["revision"], wake_sequence=1, wake_id=wake_id,
                        wake_step="Gather fresh evidence", wake_revision=goal["revision"],
                        step_revision=goal["revision"], next_step="Gather fresh evidence")
            return goal

        mutate_goal(store, child, set_ready)
        published = publish_child_event(child, wake_id, "Gather fresh evidence", "goal")["message_id"]

        # 1. Writing a matching delivery row into root or a sibling session MUST NOT ACK subagent mail.
        receiver = SimpleNamespace(session_id=worker["session_id"], _session_db=db, _project_input_goal_id=child)
        with MailStore(receiver) as inbox:
            staged = inbox.delivery(set())
        for wrong_sid in (HOME_SESSION_ID, other["session_id"]):
            db.append_message(wrong_sid, "user", staged["content"], platform_message_id=staged["message_id"],
                              display_kind="agent_message", display_metadata=staged["display_metadata"])
        with MailStore(receiver) as inbox:
            inbox.acknowledge_recorded()
        assert _mail_row(db, published)["delivered_at"] is None
        assert _mail_row(db, published)["content"] != ""

        # 2. Root queue ACK on async_delegations does NOT count as delivered to subagent:
        # publish_pending_mail() republishes once without resetting delivery_attempts,
        # never resurrects terminal 'dropped', and converges to 'dropped' at attempt budget.
        from tools.async_delegation import _MAX_DELIVERY_ATTEMPTS

        with _transaction() as conn:
            conn.execute("UPDATE async_delegations SET delivery_state='delivered', delivery_attempts=2 WHERE delegation_id=?",
                         (published,))
        assert publish_pending_mail() == 1
        assert tuple(db._read_one(
            "SELECT delivery_state, delivery_attempts FROM async_delegations WHERE delegation_id=?", (published,),
        )) == ("pending", 2)
        assert publish_pending_mail() == 0

        with _transaction() as conn:
            conn.execute("UPDATE async_delegations SET delivery_state='dropped', delivery_attempts=1 WHERE delegation_id=?",
                         (published,))
        assert publish_pending_mail() == 0
        assert db._read_one("SELECT delivery_state FROM async_delegations WHERE delegation_id=?",
                            (published,))[0] == "dropped"

        with _transaction() as conn:
            conn.execute("UPDATE async_delegations SET delivery_state='delivered', delivery_attempts=? WHERE delegation_id=?",
                         (_MAX_DELIVERY_ATTEMPTS, published))
        assert publish_pending_mail() == 0
        assert db._read_one("SELECT delivery_state FROM async_delegations WHERE delegation_id=?",
                            (published,))[0] == "dropped"

        with _transaction() as conn:
            conn.execute("UPDATE async_delegations SET delivery_state='pending', delivery_attempts=0 WHERE delegation_id=?",
                         (published,))

        # 3. Subagent mail never falls through to main session_authority / _inject_watch_notification,
        # even when recipient is paused or _project_owner cannot resolve.
        inject_spy = Mock(side_effect=AssertionError("Subagent mail must never reach _inject_watch_notification"))
        monkeypatch.setattr(runner, "_inject_watch_notification", inject_spy)
        before_admissions = list_session_admissions(authority.db, session_id=HOME_SESSION_ID, pending_only=False)
        event = _wake(db, published)
        store.pause(worker["subagent_id"], True)
        assert await runner._deliver_completion_notification(_format_gateway_process_notification(event), event) is False
        assert list_session_admissions(authority.db, session_id=HOME_SESSION_ID, pending_only=False) == before_admissions
        inject_spy.assert_not_called()
        store.pause(worker["subagent_id"], False)

        # 4. Restart recovery for a depth-1 scoped worker wake preserves project_mail_root and delivers once.
        parent_route = SimpleNamespace(session_id=coordinator["session_id"], _session_db=db, _delegate_depth=1,
                                       _project_mail_origin={**main_gateway_origin(), "project_mail_root": HOME_SESSION_ID})
        queued_id = ensure_mail_input(parent_route, store, worker, mail_id=published)
        assert queued_id is not None
        # With an active pending row on recipient, root delivered state does not trigger republish.
        with _transaction() as conn:
            conn.execute("UPDATE async_delegations SET delivery_state='delivered' WHERE delegation_id=?", (published,))
        assert publish_pending_mail() == 0
        claimed = store.claim(worker)
        assert claimed["message_id"] == queued_id
        with _transaction() as conn:
            conn.execute("UPDATE delegated_project_messages SET owner_started_at=-1 WHERE message_id=?", (queued_id,))
        monkeypatch.setattr("tools.delegate_project_recovery._owner_liveness", lambda: lambda *_: False)
        assert publish_recovery_wakeups() >= 1
        recovery_event = _wake(db, "project-recovery-")
        assert recovery_event["mail_project_message_id"] == queued_id

        # 5. Deliver mail into a compression continuation of worker, finish with NEW evidence ->
        # multiple recover() passes MUST NOT write off the child goal as without progress.
        db.end_session(worker["session_id"], "compression")
        compacted = worker["session_id"] + "-compacted"
        db.create_session(compacted, source="delegate", parent_session_id=worker["session_id"])
        db.append_message(compacted, "user", staged["content"], platform_message_id=queued_id,
                          display_kind="agent_message",
                          display_metadata={**staged["display_metadata"], "agent_mail_delivery_id": staged["message_id"]})
        with MailStore(SimpleNamespace(session_id=compacted, _session_db=db)) as inbox:
            inbox.acknowledge_recorded()
        assert _mail_row(db, published)["delivered_at"] is not None
        assert store.settle(worker, claimed, {"status": "completed", "summary": "Brand new verified finding",
                                              "session_id": compacted})
        for _ in range(4):
            goal_turn.recover()
        state = _snapshot(owner, child)
        assert state["revision"] > state["checked_revision"]
        assert (state["status"], state["wake_id"], state["attempts_without_progress"]) == ("ready", wake_id, 0)
        # Worker wake is not duplicated, and exactly one idempotent reconcile mail wakes the orchestrator.
        assert db._read_one("SELECT COUNT(*) FROM delegation_mail WHERE event_key=?",
                            ("child-goal:" + wake_id,))[0] == 1
        assert db._read_one("SELECT COUNT(*) FROM delegation_mail WHERE event_key=?",
                            (f"child-goal:{child}:reconcile:{state['revision']}",))[0] == 1


@pytest.mark.asyncio
async def test_goal_continuing_pending_mail_crash_window_and_terminal_deliveries(
    main_home, blocked_child_assignment, monkeypatch,
):
    from queue import Queue

    from hermes_runtime.adapters.state import main_gateway_origin
    from tools.async_delegation import _persist_completion, _persist_dispatch, restore_undelivered_completions
    from tools.delegate_child_goals import child_working
    from tools.delegate_project_goal import close_goal
    from tools.delegate_project_recovery import publish_recovery_wakeups
    from tools.delegate_project_store import _transaction
    from tools.process_registry import process_registry

    home, db = main_home
    main, root, coordinator, owner, child = blocked_child_assignment
    monkeypatch.setattr("agent.prompt_builder._probe_remote_backend", lambda *_: "Linux Docker fixture")
    monkeypatch.setattr(process_registry, "completion_queue", Queue())
    await gateway_owner(home, db, monkeypatch, "continuing-crash-window")
    db.patch_session_model_config(coordinator["session_id"], {"_delegate_from": HOME_SESSION_ID})
    with ProjectStore(owner) as store:
        worker = _worker(store, db, "executor", child)
        store.enqueue(worker, "Bind executor", {"goal_project_id": child})
        assert store.settle(worker, store.claim(worker), {"status": "completed", "summary": "Bound"})

    # 0. A quiet (wake=False) message does not trap the orchestrator in goal_continuing forever.
    owner._project_goal_segment.selected_id = None
    with MailStore(owner) as quiet_mail:
        quiet_mail.send(worker["subagent_id"], "Quiet note without wake", "quiet-no-wake", wake=False)
    with _transaction() as conn:
        assert child_working(conn, root) is False

    # 1. Orchestrator sends admissible wake=True message without re-select (parent_goal_id) and finishes BEFORE
    # any delegated_project_messages row exists for executor -> goal_continuing=True, published=1 immediately.
    mail_action(owner, "message", worker["subagent_id"], "Continue work via mail", "pending-stage-mail")
    with _transaction() as conn:
        assert child_working(conn, root) is True
    with ProjectStore(main) as store:
        mid = store.enqueue(coordinator, "Coordinate via mail",
                            {**main_gateway_origin(), "goal_project_id": root, "wake": True})
        claimed = store.claim(coordinator)
        receipt = {"status": "completed", "summary": "Sent instructions to executor."}
        assert store.settle(coordinator, claimed, receipt)
        assert receipt.get("goal_continuing") is True
        saved = store.message(mid)
        assert saved["published"] == 1

        # 2. Crash window between settle() and _persist_completion(): even if an older row had published=0
        # and async_delegations was still 'running' with a dead owner, recovery MUST NOT wake main.
        _persist_dispatch({"delegation_id": mid, "session_key": main_gateway_origin()["session_key"],
                           "parent_session_id": HOME_SESSION_ID, "dispatched_at": saved["accepted_at"]})
        with _transaction() as conn:
            conn.execute("UPDATE delegated_project_messages SET published=0 WHERE message_id=?", (mid,))
            conn.execute("UPDATE async_delegations SET owner_started_at=-1 WHERE delegation_id=?", (mid,))
        monkeypatch.setattr("tools.delegate_project_recovery._owner_liveness", lambda: lambda *_: False)
        monkeypatch.setattr("tools.async_delegation._owner_liveness", lambda: lambda *_: False)
        replay_queue = Queue()
        # Only subagent mail event may exist in replay_queue; NEVER a project-recovery or mid completion for main.
        restore_undelivered_completions(replay_queue)
        assert not any(evt["delegation_id"] == mid or evt["delegation_id"].startswith("project-recovery-")
                       for evt in replay_queue.queue)
        assert publish_recovery_wakeups() == 0
        # Normal _persist_completion suppresses the row cleanly.
        _persist_completion({"delegation_id": mid, "status": "completed"}, receipt)
        assert tuple(db._read_one(
            "SELECT delivery_state, event_json FROM async_delegations WHERE delegation_id=?", (mid,),
        )) == ("suppressed", None)

    # 3. Close the child goal so final orchestrator completion delivers to main once.
    with ProjectStore(owner) as store:
        close_goal(store, child, "done")
    with ProjectStore(main) as store:
        final_mid = store.enqueue(coordinator, "Aggregate final report",
                                  {**main_gateway_origin(), "goal_project_id": root, "wake": True})
        final_claim = store.claim(coordinator)
        final_result = {"status": "completed", "summary": "Final verified summary."}
        assert store.settle(coordinator, final_claim, final_result)
        assert not final_result.get("goal_continuing")
        assert store.message(final_mid)["published"] == 0
        from tools.delegate_projects import _publish_completed

        _publish_completed(store, coordinator, store.message(final_mid), final_result)
    assert _wake(db, final_mid)["summary"] == "Final verified summary."


@pytest.mark.asyncio
async def test_shared_gateway_multiplex_subagent_mail_goal_continuing_and_parent_recovery(shared_homes, monkeypatch):
    from queue import Queue

    import hermes_state
    from gateway.config import GatewayConfig
    from gateway.run import GatewayRunner, _format_gateway_process_notification
    from gateway.run_runtime import _build_profile_authority
    from gateway.session_authorities import SessionAuthorities, owner_scope
    from hermes_runtime.adapters.state import main_gateway_origin
    from hermes_state_runtime import list_session_admissions
    from tests.waiting import async_wait_until
    from tools.delegate_child_goals import publish_child_event
    from tools.delegate_project_goal import mutate_goal
    from tools.process_registry import process_registry

    root, homes = shared_homes
    for home in homes.values():
        (home / "config.yaml").write_text(
            "delegation:\n  worktree_isolation: false\n"
            "model:\n  default: gpt-4.1\n  provider: custom\n  base_url: http://127.0.0.1:9/v1\n  api_key: inert\n"
            "platform_toolsets:\n  agentready: [delegation, cronjob]\n"
        )
    monkeypatch.setattr("agent.prompt_builder._probe_remote_backend", lambda *_: "Linux Docker fixture")
    monkeypatch.setattr(hermes_state, "DEFAULT_DB_PATH", hermes_state._IMPORT_DEFAULT_DB_PATH)
    monkeypatch.setattr(process_registry, "completion_queue", Queue())
    runner = GatewayRunner(GatewayConfig(multiplex_profiles=True, sessions_dir=root / "sessions"))
    runner._primary_profile_name = "default"
    runner._served_profile_homes = homes
    runner.session_authorities = SessionAuthorities(root, multiplexed=True)
    runner.session_runtime_descriptor = {"instance_id": "shared-age12-regression"}
    worker_calls = []

    def offline_model(agent, payload, *_args, **_kwargs):
        worker_calls.append(agent.session_id)
        return _response("Shared-gateway worker verified evidence.")

    _models(monkeypatch, offline_model, lambda _goals: {})
    try:
        alpha = await _build_profile_authority(runner, "alpha", homes["alpha"], register=False)
        bravo = await _build_profile_authority(runner, "bravo", homes["bravo"], register=False)

        with owner_scope(alpha):
            main, assignment, coordinator, owner, child = _assignment_with_child(alpha.db)
            alpha.db.patch_session_model_config(coordinator["session_id"], {"_delegate_from": HOME_SESSION_ID})
            with ProjectStore(owner) as store:
                worker = _worker(store, alpha.db, "shared-worker", child)
                store.enqueue(worker, "Init shared worker", {"goal_project_id": child})
                assert store.settle(worker, store.claim(worker), {"status": "completed", "summary": "Init"})
            wake_id = f"{child}:1"
            with ProjectStore(owner) as store:
                def set_ready(goal):
                    goal.update(status="ready", checked_revision=goal["revision"], wake_sequence=1, wake_id=wake_id,
                                wake_step="Verify under shared gateway", wake_revision=goal["revision"],
                                step_revision=goal["revision"], next_step="Verify under shared gateway")
                    return goal

                mutate_goal(store, child, set_ready)
            child_mail_id = publish_child_event(child, wake_id, "Verify under shared gateway", "goal")["message_id"]

            # Orchestrator intermediate completion settles with goal_continuing=True and published=1.
            with ProjectStore(main) as store:
                orch_mid = store.enqueue(coordinator, "Intermediate turn",
                                         {**main_gateway_origin(), "goal_project_id": assignment, "wake": True})
                orch_res = {"status": "completed", "summary": "Intermediate update"}
                assert store.settle(coordinator, store.claim(coordinator), orch_res)
                assert orch_res.get("goal_continuing") is True
                assert store.message(orch_mid)["published"] == 1

        # Deliver the child_goal agent-mail through the shared multiplexed gateway runner.
        child_event = _wake(alpha.db, child_mail_id)
        assert child_event["session_key"] == "agent:alpha:agentready:home"
        assert await runner._deliver_completion_notification(
            _format_gateway_process_notification(child_event), child_event,
        ) is True
        await async_wait_until(
            lambda: alpha.db._read_one(
                "SELECT 1 FROM delegation_mail WHERE kind='result' AND target_session_id=?",
                (coordinator["session_id"],),
            ),
            what="shared-gateway worker finishes and mails orchestrator",
        )
        assert worker_calls == [worker["session_id"]]
        assert list_session_admissions(alpha.db, session_id=HOME_SESSION_ID, pending_only=False) == []
        assert not bravo.db._read_all("SELECT 1 FROM async_delegations")
        with owner_scope(alpha):
            # Child Goal has new unverified evidence; recover() must preserve it without penalty.
            goal_turn.recover()
            saved_child = _snapshot(owner, child)
            assert saved_child["revision"] > saved_child["checked_revision"]
            assert saved_child["status"] == "ready" and saved_child["attempts_without_progress"] == 0

            # Parent Goal with a verified next_step still recovers after a lost turn once child blocks.
            alpha.db._conn.execute("UPDATE delegation_mail SET delivered_at=1")
            alpha.db._conn.commit()
            _block(owner, child)
            _save_running_step(main, assignment)

        await asyncio.to_thread(runner._sweep_orphaned_completion_ledgers)
        with owner_scope(alpha):
            saved_parent = _snapshot(main, assignment)
            assert saved_parent["status"] == "ready" and saved_parent["wake_id"]
        parent_wake = _wake(alpha.db, "main-goal-")
        assert parent_wake["goal_project_id"] == assignment
        assert parent_wake["session_key"] == "agent:alpha:agentready:home"
        assert f"Saved next step: {BLOCKED_CHILD_NEXT_STEP}" in parent_wake["summary"]
        assert not bravo.db._read_all("SELECT 1 FROM async_delegations")
    finally:
        await _await_runner_tasks(runner, alpha.db)
        runner.session_store.close_all_db_handles()


def test_non_bot_mode_publish_pending_mail_does_not_republish_delivered(main_home, monkeypatch):
    from queue import Queue

    from hermes_runtime.adapters import hermes
    from tools.delegate_mail import publish_pending_mail
    from tools.delegate_mail_store import MailStore
    from tools.delegate_project_store import _transaction
    from tools.process_registry import process_registry

    _, db = main_home
    monkeypatch.setattr(hermes, "_home", None)
    monkeypatch.setattr(process_registry, "completion_queue", Queue())
    main = _actor(db)
    with ProjectStore(main) as store:
        worker = store.create("nonbot-worker", "Handle mail", "")
    db.create_session(worker["session_id"], source="delegate", parent_session_id=HOME_SESSION_ID,
                      model_config={"_delegate_from": HOME_SESSION_ID})
    with ProjectStore(main) as store:
        store.enqueue(worker, "Seed route", {"session_key": HOME_SESSION_ID, "wake": True})
    with MailStore(main) as mail:
        sent_id = mail.send(worker["subagent_id"], "Non-bot mail", "nonbot-1")["message_id"]

    assert publish_pending_mail() == 1
    with _transaction() as conn:
        conn.execute("UPDATE async_delegations SET delivery_state='delivered' WHERE delegation_id=?", (sent_id,))
    # In non-Bot-Mode (enabled() == False), delivered root queue rows MUST NOT republish endlessly.
    assert publish_pending_mail() == 0
    assert db._read_one("SELECT delivery_state FROM async_delegations WHERE delegation_id=?", (sent_id,))[0] == "delivered"


async def _await_runner_tasks(runner, db=None):
    from tests.waiting import async_wait_until
    from tools import async_delegation

    def _idle():
        if any(not task.done() for task in getattr(runner, "_background_tasks", ())):
            return False
        with async_delegation._records_lock:
            if any(r.get("status") in async_delegation._ACTIVE_STATES for r in async_delegation._records.values()):
                return False
        if db is not None and db._read_one("SELECT 1 FROM delegated_project_messages WHERE state='running'"):
            return False
        return True

    await async_wait_until(_idle, timeout=20, what="runner background tasks and async delegations finish")


@pytest.mark.asyncio
async def test_project_recovery_failed_mail_wake_retry_and_child_reconcile_unblocks(main_home, monkeypatch):
    from queue import Queue

    from gateway.run import _format_gateway_process_notification
    from hermes_runtime.adapters.goal_turn import _GoalJudgment
    from hermes_runtime.adapters.state import main_gateway_origin
    from hermes_state_runtime import list_session_admissions
    from tests.waiting import async_wait_until
    from tools.async_delegation import _MAX_DELIVERY_ATTEMPTS
    from tools.delegate_child_goals import child_event_state, publish_child_event
    from tools.delegate_mail import publish_pending_mail
    from tools.delegate_mail_work import ensure_mail_input
    from tools.delegate_project_goal import mutate_goal
    from tools.delegate_project_recovery import publish_recovery_wakeups
    from tools.delegate_project_store import _transaction
    from tools.delegate_projects import _SyncJoin
    from tools.process_registry import process_registry

    home, db = main_home
    _offline_delegation_config(home)
    monkeypatch.setattr("agent.prompt_builder._probe_remote_backend", lambda *_: "Linux Docker fixture")
    monkeypatch.setattr(process_registry, "completion_queue", Queue())
    runner, authority = await gateway_owner(home, db, monkeypatch, "recovery-retry-reconcile")
    _main, _root, coordinator, owner, child = _assignment_with_child(db)
    owner._delegate_depth = 1
    db.patch_session_model_config(coordinator["session_id"], {"_delegate_from": HOME_SESSION_ID})
    with ProjectStore(owner) as store:
        worker = _worker(store, db, "worker", child)
        store.enqueue(worker, "Seed worker", {"goal_project_id": child})
        assert store.settle(worker, store.claim(worker), {"status": "completed", "summary": "Seeded"})

    reconciled = []

    def offline_model(agent, payload, *_args, **_kwargs):
        if agent.session_id == coordinator["session_id"]:
            reconciled.append(json.dumps(payload["messages"]))
            return _response("Orchestrator reconciled child goal evidence.")
        return _response("Worker delivered fresh verified evidence.")

    def verify_child(goals):
        verdicts = {}
        for pid, data in goals.items():
            refs = tuple(ref for ref, item in data["evidence"].items()
                         if "fresh verified evidence" in json.dumps(item))
            verdicts[pid] = _GoalJudgment(evidence=refs) if refs else _GoalJudgment(
                missing_evidence="Wait for worker", next_step="Collect evidence",
            )
        return verdicts

    _models(monkeypatch, offline_model, verify_child)

    # 1. Live project-recovery-* execution for an interrupted depth-1 worker resumes and mails orchestrator.
    wake_id = f"{child}:1"
    with ProjectStore(owner) as store:
        def set_ready(goal):
            goal.update(status="ready", checked_revision=goal["revision"], wake_sequence=1, wake_id=wake_id,
                        wake_step="Collect evidence", wake_revision=goal["revision"],
                        step_revision=goal["revision"], next_step="Collect evidence")
            return goal

        mutate_goal(store, child, set_ready)
    wake_mail_id = publish_child_event(child, wake_id, "Collect evidence", "goal")["message_id"]
    parent_route = SimpleNamespace(session_id=coordinator["session_id"], _session_db=db, _delegate_depth=1,
                                   _project_mail_origin={**main_gateway_origin(), "project_mail_root": HOME_SESSION_ID})
    with ProjectStore(parent_route) as store:
        queued_id = ensure_mail_input(parent_route, store, worker, mail_id=wake_mail_id)
        claimed = store.claim(worker)
        assert claimed["message_id"] == queued_id
    with _transaction() as conn:
        conn.execute("UPDATE delegated_project_messages SET owner_started_at=-1 WHERE message_id=?", (queued_id,))
    monkeypatch.setattr("tools.delegate_project_recovery._owner_liveness", lambda: lambda *_: False)
    assert publish_recovery_wakeups() >= 1
    recovery_event = _wake(db, "project-recovery-")
    assert recovery_event["mail_project_message_id"] == queued_id
    assert await runner._deliver_completion_notification(
        _format_gateway_process_notification(recovery_event), recovery_event,
    ) is True
    await async_wait_until(
        lambda: db._read_one(
            "SELECT 1 FROM delegation_mail WHERE kind='result' AND event_key=?", ("result:" + queued_id,),
        ),
        what="depth-1 project-recovery finishes and sends result mail",
    )
    await _await_runner_tasks(runner)
    assert _mail_row(db, wake_mail_id)["delivered_at"] is not None
    assert list_session_admissions(authority.db, session_id=HOME_SESSION_ID, pending_only=False) == []

    # 2. Failed mail-wake retries cleanly via a fresh pending row and actually delivers on retry.
    owner._project_goal_segment.selected_id = child
    retry_mail_id = mail_action(owner, "message", worker["subagent_id"], "Retryable payload", "retry-1")["message_id"]
    with ProjectStore(parent_route) as store:
        assert ensure_mail_input(parent_route, store, worker, mail_id=retry_mail_id) is not None
        assert store.settle(worker, store.claim(worker), {"status": "failed", "error": "transient failure"})
    with _transaction() as conn:
        conn.execute("UPDATE async_delegations SET delivery_state='delivered', delivery_attempts=1 WHERE delegation_id=?",
                     (retry_mail_id,))
    assert publish_pending_mail() == 1
    retry_event = _wake(db, retry_mail_id)
    assert await runner._deliver_completion_notification(
        _format_gateway_process_notification(retry_event), retry_event,
    ) is True
    await async_wait_until(lambda: _mail_row(db, retry_mail_id)["delivered_at"] is not None,
                           what="retried mail-wake delivers undelivered mail")
    await _await_runner_tasks(runner)
    from tools.delegate_mail_work import mail_wake_attempts

    with _transaction() as conn:
        assert mail_wake_attempts(conn, worker["subagent_id"], retry_mail_id) == 2
    assert db._read_one(
        "SELECT state FROM delegated_project_messages WHERE subagent_id=? AND event_key LIKE ?",
        (worker["subagent_id"], f"%mail-wake:{retry_mail_id}:retry:1"),
    )[0] == "completed"

    # 3. Persistently failing mail-wake (before history records delivery) converges to terminal 'dropped'
    # within _MAX_DELIVERY_ATTEMPTS without looping forever.
    doomed_id = mail_action(owner, "message", worker["subagent_id"], "Doomed payload", "doomed-1")["message_id"]
    with monkeypatch.context() as failing:
        failing.setattr("tools.delegate_tool._run_child_lifecycle",
                        lambda **_k: (_ for _ in ()).throw(RuntimeError("pre-record failure")))
        for _ in range(_MAX_DELIVERY_ATTEMPTS + 2):
            if db._read_one("SELECT delivery_state FROM async_delegations WHERE delegation_id=?", (doomed_id,))[0] != "pending":
                break
            doomed_event = _wake(db, doomed_id)
            await runner._deliver_completion_notification(_format_gateway_process_notification(doomed_event), doomed_event)
            await _await_runner_tasks(runner)
            publish_pending_mail()
    assert _mail_row(db, doomed_id)["delivered_at"] is None
    assert db._read_one("SELECT delivery_state FROM async_delegations WHERE delegation_id=?", (doomed_id,))[0] == "dropped"
    assert publish_pending_mail() == 0

    # 4. Blocker #2: if orchestrator crashes/misses result mail after consumed_child_wake with new evidence,
    # recover() publishes one idempotent reconcile event and orchestrator wakes to verify & close the Child Goal.
    with _transaction() as conn:
        conn.execute("UPDATE delegation_mail SET delivered_at=1 WHERE kind='result' AND delivered_at IS NULL")
    for _ in range(3):
        goal_turn.recover()
    state = _snapshot(owner, child)
    reconcile_key = f"child-goal:{child}:reconcile:{state['revision']}"
    reconcile_row = db._read_one("SELECT message_id, origin_json FROM delegation_mail WHERE event_key=?", (reconcile_key,))
    assert reconcile_row is not None
    assert db._read_one("SELECT COUNT(*) FROM delegation_mail WHERE event_key=?", (reconcile_key,))[0] == 1
    reconcile_event = _wake(db, reconcile_row[0])
    assert await runner._deliver_completion_notification(
        _format_gateway_process_notification(reconcile_event), reconcile_event,
    ) is True
    await async_wait_until(lambda: _snapshot(owner, child)["status"] == "done",
                           what="reconcile wakes orchestrator to verify and close child goal")
    await _await_runner_tasks(runner, db)
    assert reconciled
    with _transaction() as conn:
        assert child_event_state(conn, reconcile_row[1]) == "closed"
    assert list_session_admissions(authority.db, session_id=HOME_SESSION_ID, pending_only=False) == []

    # 5. High 3: _SyncJoin unclaims on rollback and post-commit publish_pending_mail errors do not fail settle().
    join = _SyncJoin()
    rolled_result = {"status": "completed", "summary": "Rolled back"}
    monkeypatch.setattr("tools.delegate_mail_work.write_result_mail", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("db boom")))
    with ProjectStore(owner) as store:
        mid = store.enqueue(worker, "Rollback test", {})
        claim = store.claim(worker)
        with pytest.raises(RuntimeError, match="db boom"):
            store.settle(worker, claim, rolled_result, sync_join=join, result_envelope={"child": {}})
        assert join.close() == []
        assert store.message(mid)["state"] == "running"
    monkeypatch.setattr("tools.delegate_mail_work.write_result_mail", lambda *_a, **_k: True)
    monkeypatch.setattr("tools.delegate_mail.publish_pending_mail", lambda: (_ for _ in ()).throw(RuntimeError("publish down")))
    with ProjectStore(owner) as store:
        assert store.settle(worker, claim, {"status": "completed", "summary": "Committed cleanly"},
                            result_envelope={"child": {}}) is True
        assert store.message(mid)["state"] == "completed"
