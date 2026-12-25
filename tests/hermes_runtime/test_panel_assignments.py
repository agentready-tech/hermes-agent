"""Panel reads only owned delegation histories and controls Assignments."""
from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from hermes_runtime.sessions import HOME_SESSION_ID
from tests.hermes_runtime.test_panel_main_bootstrap import resume, runtime
from tests.hermes_runtime.test_panel_subagents import call
from tools.assignments import AssignmentStore
from tools.delegate_project_store import ProjectStore

pytest_plugins = ['tests.hermes_runtime.test_main_schedule_tools']


def _actor(db, sid=HOME_SESSION_ID, **extra):
    return SimpleNamespace(_session_db=db, session_id=sid, **extra)


def _open(actor, title, *, criteria='Return a verified result', tracker_ref=None):
    with AssignmentStore(actor) as store:
        return store.open(title=title, goal=title, criteria=criteria, tracker_ref=tracker_ref)['assignment_id']


def _worker(store, db, name, assignment_id=None):
    node = store.create(name, name, '', assignment_id=assignment_id)
    child = node['session_id']
    db.create_session(child, source='delegate', parent_session_id=store.parent_id,
                      model_config={'_delegate_from': store.parent_id})
    return node


def _dispatch(store, db, node, assignment_id, text):
    message = store.enqueue(node, text, {'assignment_id': assignment_id}, assignment_id=assignment_id)
    claimed = store.claim(node)
    assert claimed['message_id'] == message
    child = node['session_id']
    db.append_message(child, 'user', text, platform_message_id=message)
    db.append_message(child, 'tool', text + ' output', tool_name='local_test', tool_call_id=message)
    db.append_message(child, 'assistant', text + ' result', finish_reason='stop')
    store.settle(node, claimed, {'status': 'completed', 'summary': text + ' result'})
    return message


async def _call_panel(connection, operation, **payload):
    response = await call(connection, operation, **payload)
    assert 'error' not in response, response
    return response['result']


@pytest.mark.asyncio
async def test_assignment_result_is_separate_from_criteria_and_only_in_details(main_home, monkeypatch):
    home, db = main_home
    actor = _actor(db)
    aid = _open(actor, 'Check prices', criteria='Compare all five')
    with AssignmentStore(actor) as store:
        store.close(aid, result='<think>private</think>Total 580')
    _, connection = runtime(home, db, monkeypatch)
    assert 'error' not in await resume(connection)
    listing = await _call_panel(connection, 'assignments')
    assert 'result' not in listing['goals'][0]
    detail = (await _call_panel(connection, 'graph', project_id=aid))['goal']
    assert detail['verification'] == 'Compare all five'
    assert detail['result'] == 'Total 580'


@pytest.mark.asyncio
async def test_graph_surfaces_blocked_assignment_and_worker_status(main_home, monkeypatch):
    home, db = main_home
    main = _actor(db)
    assignment = _open(main, "Complete the review and QA")
    with AssignmentStore(main) as astore:
        astore.update(assignment, status="blocked", blocker="QA access is missing",
                      unblock="The stand owner authorizes access")
    with ProjectStore(main) as store:
        coordinator = _worker(store, db, "orchestrator", assignment)
        store.enqueue(coordinator, "Coordinate QA", {"assignment_id": assignment, "wake": True},
                      assignment_id=assignment)

    _, connection = runtime(home, db, monkeypatch)
    assert "error" not in await resume(connection)
    graph = await _call_panel(connection, "graph", project_id=assignment)
    assert graph["goal"]["status"] == "blocked"
    assert graph["goal"]["blocker"] == "QA access is missing"
    assert graph["goal"]["unblock"] == "The stand owner authorizes access"
    [node] = [node for node in graph["nodes"] if node["id"] == coordinator["subagent_id"]]
    assert node["status"] == "pending"


@pytest.mark.asyncio
async def test_owned_graph_and_paged_timeline_use_exact_dispatch_receipts(main_home, monkeypatch):
    from tools.delegate_mail import mail_action

    home, db = main_home
    actor = _actor(db)
    first = _open(actor, 'First assignment')
    second = _open(actor, 'Second assignment')
    with ProjectStore(actor) as store:
        shared = _worker(store, db, 'shared worker', first)
        _dispatch(store, db, shared, first, 'first dispatched')
        _dispatch(store, db, shared, second, 'second dispatched')
        dedicated = _worker(store, db, 'dedicated worker', first)
        _dispatch(store, db, dedicated, first, 'orchestrate')
        _dispatch(store, db, dedicated, second, 'orchestrate second')
    coordinator = _actor(db, dedicated['session_id'], _assignment_id=first)
    other_coordinator = _actor(db, dedicated['session_id'], _assignment_id=second)
    with ProjectStore(coordinator) as store:
        leaf = _worker(store, db, 'leaf-first', first)
        _dispatch(store, db, leaf, first, 'Secondary')
        role = _worker(store, db, 'role worker', first)
        _dispatch(store, db, role, first, 'Scoped role')
        _dispatch(store, db, role, second, 'Other role')
    mail_action(coordinator, 'message', role['subagent_id'], 'First role coordination', 'first-role-mail')
    mail_action(other_coordinator, 'message', role['subagent_id'], 'Other role coordination', 'other-role-mail')
    db.create_session('root-one-shot', source='subagent', parent_session_id=HOME_SESSION_ID)
    db.append_message('root-one-shot', 'user', 'Unlinked direct request')
    db.create_session('unrelated-parent', source='cli')
    db.create_session('unrelated-child', source='subagent', parent_session_id='unrelated-parent')

    _, connection = runtime(home, db, monkeypatch)
    assert 'error' in await call(connection, 'assignments')
    assert 'error' not in await resume(connection)
    listing = await _call_panel(connection, 'assignments', limit=1)
    assert listing['goals'][0]['project_id'] == second
    assert (await _call_panel(connection, 'assignments', before=listing['page']['before']))['goals'][0]['project_id'] == first
    first_scope = await _call_panel(connection, 'graph', project_id=first)
    assert first_scope['goal']['verification'] == 'Return a verified result'
    nodes = {node['id']: node['parent_id'] for node in first_scope['nodes']}
    assert nodes == {shared['subagent_id']: 'main', dedicated['subagent_id']: 'main',
                     leaf['subagent_id']: dedicated['subagent_id'], role['subagent_id']: dedicated['subagent_id']}
    assert next(node for node in first_scope['nodes'] if node['id'] == role['subagent_id'])['status'] == 'completed'
    assert 'root-one-shot' in {row['id'] for row in (await _call_panel(connection, 'graph'))['nodes']}
    args = {'project_id': first, 'tools': True, 'node_ids': [{'id': key, 'parent_id': value} for key, value in nodes.items()]}
    newest = await _call_panel(connection, 'timeline', **args, limit=2)
    older = await _call_panel(connection, 'timeline', **args, before=newest['page']['before'])
    events = older['events'] + newest['events']
    assert len({row['id'] for row in events}) == len(events)
    texts = {row['text'] for row in events}
    assert {'first dispatched', 'first dispatched result', 'first dispatched output', 'Secondary result',
            'Scoped role result', 'Scoped role output', 'First role coordination'}.issubset(texts)
    assert all('second dispatched' not in value and 'Other role' not in value for value in texts)
    assert 'error' in await call(connection, 'timeline', node_ids=[{'id': 'unrelated-child', 'parent_id': 'main'}])


@pytest.mark.asyncio
async def test_pause_resume_and_cancel_sync_linked_timers_and_isolate_other_assignments(main_home, monkeypatch):
    from cron.jobs import get_job
    from hermes_runtime.standalone.events import admit_cron
    from tools.cronjob_tools import cronjob

    home, db = main_home
    actor = _actor(db)
    first = _open(actor, 'Wait for supplier')
    other = _open(actor, 'Keep working')
    timer = json.loads(cronjob(
        action='create', assignment_id=first, schedule='every 15m', prompt='Check the supplier thread',
    ))
    assert timer['success'] is True
    timer_id = timer['job_id']
    with ProjectStore(actor) as store:
        worker = _worker(store, db, 'shared', first)
        held = store.enqueue(worker, 'waited task', {'assignment_id': first}, assignment_id=first)
        unaffected = store.enqueue(worker, 'unaffected task', {'assignment_id': other}, assignment_id=other)
    _, connection = runtime(home, db, monkeypatch)
    await resume(connection)
    owner = connection.actor
    connection.actor = replace(owner, capabilities=frozenset({'session:read'}))
    assert 'error' in await call(connection, 'control', project_id=first, action='pause')
    connection.actor = owner

    card = (await _call_panel(connection, 'graph', project_id=first))['goal']
    assert card['status'] == 'running' and card['next_check_at'] == get_job(timer_id)['next_run_at']
    paused = await _call_panel(connection, 'control', project_id=first, action='pause')
    assert paused['goal']['status'] == 'paused'
    job = get_job(timer_id)
    assert job['enabled'] is False and job['state'] == 'paused'
    admitted = admit_cron(job, execution_id='paused-check')
    assert admitted[0] is False and admitted[3] == 'assignment_paused'
    with ProjectStore(actor) as store:
        active = store.claim(worker)
        assert active['message_id'] == unaffected
        store.settle(worker, active, {'status': 'completed', 'summary': 'Done'})
        assert store.claim(worker) is None and store.message(held)['state'] == 'pending'

    resumed = await _call_panel(connection, 'control', project_id=first, action='resume')
    assert resumed['goal']['project_id'] == first and resumed['goal']['status'] == 'running'
    assert get_job(timer_id)['enabled'] is True
    with ProjectStore(actor) as store:
        active = store.claim(worker)
        assert active['message_id'] == held
        store.release(active)

    await _call_panel(connection, 'control', project_id=first, action='pause')
    cancelled = await _call_panel(connection, 'control', project_id=first, action='cancel')
    assert cancelled['goal']['status'] == 'cancelled'
    assert get_job(timer_id) is None
    with ProjectStore(actor) as store:
        assert store.message(held)['state'] == 'cancelled'
        assert store.message(unaffected)['state'] == 'completed'
    listing = await _call_panel(connection, 'assignments')
    assert [goal['project_id'] for goal in listing['goals']] == [other, first]


@pytest.mark.asyncio
async def test_nested_worker_inherits_each_accepted_dispatch_and_recovered_input(main_home, monkeypatch):
    from tools import delegate_projects, delegate_tool

    home, db = main_home
    owner = _actor(db)
    first = _open(owner, 'First')
    second = _open(owner, 'Second')
    monkeypatch.setattr(delegate_tool, '_load_config', dict)
    monkeypatch.setattr(delegate_tool, '_resolve_delegation_credentials', lambda *_: {
        'provider': 'custom', 'base_url': None, 'api_key': None, 'api_mode': None,
    })
    monkeypatch.setattr(delegate_tool, '_build_child_preserving_parent_tools', lambda **kw: SimpleNamespace(
        _session_db=db, session_id=kw['session_id'], ephemeral_system_prompt='worker',
        _progress_identity_ref={}, _delegate_depth=1))
    monkeypatch.setattr(delegate_projects, 'recover_projects', lambda *_: [])
    monkeypatch.setattr('tools.delegate_project_store._owner_liveness', lambda: lambda *_: False)
    task = [{'project': 'same-nested-worker', 'goal': 'Same instruction'}]

    with ProjectStore(owner) as store:
        worker = _worker(store, db, 'shared coordinator', first)
        gone_id = store.enqueue(worker, 'First dispatch', {'assignment_id': first}, assignment_id=first)
        assert store.claim(worker)['message_id'] == gone_id
        db.append_message(worker['session_id'], 'user', 'First dispatch', platform_message_id=gone_id)
        next_input = store.enqueue(worker, 'Second dispatch', {'assignment_id': second}, assignment_id=second)
        recovering = store.claim(worker)
        assert recovering['recovering'] and recovering['message_id'] == gone_id
        child, _ = delegate_projects._build_child(owner, store, worker, recovering)
        assert child._assignment_id == first
        first_child = delegate_projects.project_action(child, 'spawn', tasks=task)['projects'][0]
        assert first_child['assignment_id'] == first
        assert delegate_projects.project_action(child, 'spawn', tasks=task)['projects'][0]['message_id'] == first_child['message_id']
        store.settle(worker, recovering, {'status': 'completed', 'summary': 'First queued'})
        fresh = store.claim(worker)
        assert fresh['message_id'] == next_input
        child, _ = delegate_projects._build_child(owner, store, worker, fresh)
        assert child._assignment_id == second
        second_child = delegate_projects.project_action(child, 'spawn', tasks=task)['projects'][0]
        assert second_child['assignment_id'] == second
        store.settle(worker, fresh, {'status': 'completed', 'summary': 'Second queued'})
        assert first_child['subagent_id'] == second_child['subagent_id']
        assert first_child['message_id'] != second_child['message_id']

    _, connection = runtime(home, db, monkeypatch)
    await resume(connection)
    graph_first = await _call_panel(connection, 'graph', project_id=first)
    graph_second = await _call_panel(connection, 'graph', project_id=second)
    for graph in [graph_first, graph_second]:
        assert {row['id'] for row in graph['nodes']} == {worker['subagent_id'], first_child['subagent_id']}
    await _call_panel(connection, 'control', project_id=first, action='pause')
    with ProjectStore(child) as store:
        nested = store.get(first_child['subagent_id'])
        active = store.claim(nested)
        assert active['message_id'] == second_child['message_id']
        store.settle(nested, active, {'status': 'completed', 'summary': 'Second done'})
        assert store.claim(nested) is None
        assert store.message(first_child['message_id'])['assignment_id'] == first
        assert store.message(second_child['message_id'])['assignment_id'] == second
    await _call_panel(connection, 'control', project_id=first, action='cancel')
    with ProjectStore(child) as store:
        assert store.message(first_child['message_id'])['state'] == 'cancelled'
        assert store.message(second_child['message_id'])['state'] == 'completed'


@pytest.mark.asyncio
async def test_recovery_wake_obeys_assignment_pause_and_resume(main_home, monkeypatch):
    from tools.delegate_project_recovery import publish_recovery_wakeups

    home, db = main_home
    actor = _actor(db)
    target = _open(actor, 'Resume this specific assignment')
    other = _open(actor, 'Continue independently')
    with AssignmentStore(actor) as astore:
        astore.pause(target)
    with ProjectStore(actor) as store:
        worker = _worker(store, db, 'paused worker', target)
        store.enqueue(worker, 'Paused dispatch', {'assignment_id': target, 'wake': True}, assignment_id=target)
        unrelated_worker = _worker(store, db, 'active worker', other)
        unrelated = store.enqueue(unrelated_worker, 'Active pending work', {'assignment_id': other, 'wake': True}, assignment_id=other)
    monkeypatch.setattr('tools.delegate_project_recovery._owner_liveness', lambda: lambda *_: False)
    assert publish_recovery_wakeups() == 1
    recovery_events = [json.loads(row['event_json']) for row in db._read_all(
        "SELECT event_json FROM async_delegations WHERE delegation_id LIKE 'project-recovery-%'")]
    assert len(recovery_events) == 1 and unrelated in recovery_events[0]['summary']

    _, connection = runtime(home, db, monkeypatch)
    await resume(connection)
    await _call_panel(connection, 'control', project_id=target, action='resume')
    assert publish_recovery_wakeups() == 1


def _deliver_mail(db, receiver, suffix=''):
    from tools.delegate_mail_store import MailStore

    with MailStore(receiver) as store:
        body = store.delivery(set())
        db.append_message(receiver.session_id, 'user', body['content'] + suffix, platform_message_id=body['message_id'],
                          display_kind=body['display_kind'], display_metadata=body['display_metadata'])
        store.acknowledge_recorded()


@pytest.mark.asyncio
async def test_assignment_mail_recovers_persisted_body_and_projects_exact_scope(main_home, monkeypatch):
    from tools.delegate_mail import mail_action
    from tools.delegate_mail_store import MailStore

    home, db = main_home
    actor = _actor(db)
    first = _open(actor, 'First')
    other = _open(actor, 'Other')
    with ProjectStore(actor) as store:
        shared = _worker(store, db, 'shared worker', first)
        _dispatch(store, db, shared, first, 'First dispatch')
        _dispatch(store, db, shared, other, 'Other dispatch')
        peer = _worker(store, db, 'peer', first)
        _dispatch(store, db, peer, first, 'Peer dispatch')
    actor._assignment_id = first
    sent = mail_action(actor, 'message', shared['subagent_id'], 'First mail after ack', 'first-mail')
    actor._assignment_id = other
    mail_action(actor, 'message', shared['subagent_id'], 'Other private assignment', 'other-mail')
    shared_agent = _actor(db, shared['session_id'], _assignment_id=first)
    peer_agent = _actor(db, peer['session_id'])
    peer_message = mail_action(shared_agent, 'message', peer['subagent_id'], 'Sibling conversation', 'peer-mail')
    with MailStore(peer_agent) as store:
        store.send(shared['subagent_id'], 'Synthetic service result', kind='result', wake=False)
        store.send(shared['subagent_id'], 'Unscoped peer mail', wake=False)
    _deliver_mail(db, shared_agent, '\n\nRelevant memory (verify its sources):\nPRIVATE context')
    _deliver_mail(db, peer_agent)
    assert db._read_one('SELECT content FROM delegation_mail WHERE message_id=?', (sent['message_id'],))['content'] == ''

    _, connection = runtime(home, db, monkeypatch)
    await resume(connection)
    params = {'node_ids': [{'id': row['subagent_id'], 'parent_id': 'main'} for row in (shared, peer)]}
    node = {'type': 'node', 'id': shared['subagent_id']}
    scoped = await _call_panel(connection, 'timeline', **params, project_id=first, selection=node)
    mail = {event['id']: event for event in scoped['events'] if event['kind'] == 'message'}
    assert set(mail) == {'mail:' + sent['message_id'], 'mail:' + peer_message['message_id']}
    assert mail['mail:' + sent['message_id']]['text'] == 'First mail after ack'
    assert (mail['mail:' + peer_message['message_id']]['from'], mail['mail:' + peer_message['message_id']]['to']) == (
        shared['subagent_id'], peer['subagent_id'])
    edge = await _call_panel(connection, 'timeline', **params, project_id=first, selection={**node, 'type': 'edge'})
    assert [row['text'] for row in edge['events'] if row['kind'] == 'message'] == ['First mail after ack']
    overall = await _call_panel(connection, 'timeline', **params)
    assert {row['text'] for row in overall['events'] if row['kind'] == 'message'} == {
        'First mail after ack', 'Other private assignment', 'Sibling conversation', 'Unscoped peer mail'}
    assert '[Agent message ' not in json.dumps(overall)
    assert 'PRIVATE context' not in json.dumps(overall)


@pytest.mark.asyncio
async def test_one_shot_cards_project_actual_completion_and_legacy_unknown(main_home, monkeypatch):
    from tools.delegate_tool_child_run import _ChildRun

    home, db = main_home
    for status in ('failed', 'interrupted', 'completed', 'unknown'):
        sid = 'one-shot-' + status
        db.create_session(sid, source='subagent', parent_session_id=HOME_SESSION_ID)
        child = SimpleNamespace(_session_db=db, session_id=sid)
        if status != 'unknown':
            run = _ChildRun(child, None, 0, 'Fixture check', None, None)
            entry = {'status': status, 'duration_seconds': 0}
            if status == 'failed':
                run.finish_failed(entry, None, preview='Fixture failure')
            else:
                run.emit_complete({}, entry, 0)
        db.end_session(sid, 'agent_close')
    _, connection = runtime(home, db, monkeypatch)
    await resume(connection)
    graph = await _call_panel(connection, 'graph')
    assert {node['id']: node['status'] for node in graph['nodes']} == {
        'one-shot-' + status: status for status in ('failed', 'interrupted', 'completed', 'unknown')}


@pytest.mark.asyncio
async def test_child_pagination_uses_equal_pages_without_overlap(main_home, monkeypatch):
    home, db = main_home
    actor = _actor(db)
    goal = _open(actor, 'Page secondary delegates')
    with ProjectStore(actor) as store:
        root = _worker(store, db, 'coordinator', goal)
    with ProjectStore(_actor(db, root['session_id'])) as store:
        for index in range(14):
            _worker(store, db, f'node-{index}', goal)
    _, connection = runtime(home, db, monkeypatch)
    await resume(connection)
    first = await _call_panel(connection, 'graph', project_id=goal)
    initial, *children = first['nodes']
    second = await _call_panel(connection, 'graph', project_id=goal, parent_id=initial['id'], before=initial['child_page']['before'])
    third = await _call_panel(connection, 'graph', project_id=goal, parent_id=initial['id'], before=second['page']['before'])
    assert [len(children), len(second['nodes']), len(third['nodes'])] == [6, 6, 2]
    assert len({node['id'] for node in children + second['nodes'] + third['nodes']}) == 14


@pytest.mark.asyncio
async def test_selected_root_pages_through_child_assignment_ids(main_home, monkeypatch):
    from tests.hermes_runtime.test_assignments import _actor as actor, _assignment, _claim_child

    monkeypatch.setattr("tools.delegate_tool._get_max_spawn_depth", lambda: 3)
    home, db = main_home
    main = actor(db)
    root = _assignment(main, "open", title="Root")["assignment_id"]
    owner, _, _ = _claim_child(main, root, "orchestrator")
    dev = _assignment(owner, "open", title="Dev")["assignment_id"]
    worker, project, _ = _claim_child(owner, dev, "worker")
    backend = _assignment(worker, "open", title="Backend")["assignment_id"]
    _, leaf, message = _claim_child(worker, backend, "backend")
    _, connection = runtime(home, db, monkeypatch)
    await resume(connection)
    goals = await _call_panel(connection, "assignments")
    assert [g["project_id"] for g in goals["goals"]] == [root]
    graph = await _call_panel(connection, "graph", project_id=root, parent_id=project["subagent_id"])
    (item,) = graph["nodes"]
    assert item["id"] == leaf["subagent_id"]
    events = await _call_panel(
        connection, "timeline", project_id=root, node_ids=[{"id": item["id"], "parent_id": item["parent_id"]}]
    )
    assert [event["id"] for event in events["events"]] == ["open:" + root, "dispatch:" + message["message_id"]]


def _schedule_review(aid, schedule='every 5m'):
    from tests.hermes_runtime.test_main_schedule_tools import _tool

    created = _tool('create', assignment_id=aid, schedule=schedule, prompt='Original task: run deployment')
    assert created['success'], created
    return created['job_id']


@pytest.mark.asyncio
async def test_waiting_card_requires_next_run(main_home, monkeypatch):
    from cron.jobs import get_job, remove_job
    home, db = main_home
    actor = _actor(db)
    aid = _open(actor, 'Track pipeline')
    with AssignmentStore(actor) as store:
        store.update(aid, status='waiting')
    _, connection = runtime(home, db, monkeypatch)
    await resume(connection)

    async def check(status, next_run=None):
        listing = await _call_panel(connection, 'assignments')
        detail = (await _call_panel(connection, 'graph', project_id=aid))['goal']
        assert listing['goals'][0]['status'] == detail['status'] == status
        assert detail['next_check_at'] == next_run

    await check('ready')
    jid = _schedule_review(aid)
    await check('waiting', get_job(jid)['next_run_at'])
    assert remove_job(jid)
    await check('ready')
    with AssignmentStore(actor) as store:
        store.update(aid, status='waiting', blocker='Needs approval', unblock='Confirm in main')
    await check('blocked')


@pytest.mark.parametrize('ending', ['expire', 'remove', 'no_change'])
def test_last_timer_requests_one_review(main_home, monkeypatch, ending):
    from datetime import timedelta
    from cron import jobs
    from hermes_runtime.adapters.inbox import HomeInbox

    actor = _actor(main_home[1])
    aid = _open(actor, 'Track pipeline')
    with AssignmentStore(actor) as store:
        store.update(aid, status='waiting')
    first = _schedule_review(aid)
    last = _schedule_review(aid)
    inbox = HomeInbox()
    assert jobs.remove_job(first)
    assert not inbox.pending()
    if ending == 'expire':
        now = jobs._hermes_now()
        jobs.update_job(last, {'expires_at': (now + timedelta(minutes=8)).isoformat()})
        monkeypatch.setattr(jobs, '_hermes_now', lambda: now + timedelta(minutes=9))
    elif ending == 'remove':
        assert jobs.remove_job(last)
    else:
        jobs.update_job(last, {'repeat': 1})
        assert jobs.mark_job_run(last, True, status='no_change')
    jobs.get_due_jobs()
    jobs.get_due_jobs()
    [(identity, content)] = inbox.pending()
    assert aid in content and last in content
    assert 'Original task' not in content


def test_expiry_retries_after_inbox_failure(main_home, monkeypatch):
    import sqlite3
    from datetime import timedelta
    from cron import jobs
    from hermes_runtime.adapters.inbox import HomeInbox

    aid = _open(_actor(main_home[1]), 'Review retry')
    jid = _schedule_review(aid)
    now = jobs._hermes_now()
    jobs.update_job(jid, {'expires_at': (now + timedelta(minutes=8)).isoformat()})
    monkeypatch.setattr(jobs, '_hermes_now', lambda: now + timedelta(minutes=9))

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError('database is locked')

    with monkeypatch.context() as patch:
        patch.setattr(HomeInbox, 'enqueue', fail)
        assert jobs.get_due_jobs() == []
    jobs.get_due_jobs()
    jobs.get_due_jobs()
    assert len(HomeInbox().pending()) == 1


def test_last_timer_expiry_uses_shared_wake_once(main_home, monkeypatch):
    from datetime import timedelta
    from cron import jobs
    from hermes_runtime.adapters.inbox import HomeInbox

    actor = _actor(main_home[1])
    aid = _open(actor, 'Watch for supplier reply')
    now = jobs._hermes_now()
    for _ in range(2):
        jid = _schedule_review(aid)
        jobs.update_job(jid, {'expires_at': (now + timedelta(minutes=10)).isoformat()})
    monkeypatch.setattr(jobs, '_hermes_now', lambda: now + timedelta(minutes=11))
    monkeypatch.setattr('hermes_runtime.adapters.state.main_gateway_origin',
                        lambda: {'session_key': 'agent:home', 'origin_session_id': HOME_SESSION_ID})
    jobs.get_due_jobs()
    jobs.get_due_jobs()
    inbox = HomeInbox()
    assert not inbox.pending()
    with inbox.transaction() as conn:
        [(sid, event)] = conn.execute('SELECT parent_session_id,event_json FROM async_delegations')
    assert sid == HOME_SESSION_ID
    assert aid in json.loads(event)['summary']
    assert 'Original task' not in event


@pytest.mark.parametrize('action', ['done', 'cancelled', 'blocked', 'paused', 'admitted'])
def test_end_timer_does_not_duplicate_or_reopen_work(main_home, action):
    from cron import jobs
    from hermes_runtime.adapters.inbox import HomeInbox

    actor = _actor(main_home[1])
    aid = _open(actor, 'Finish review')
    jid = _schedule_review(aid)
    if action == 'admitted':
        jobs.update_job(jid, {'repeat': 1})
        assert jobs.mark_job_run(jid, True, status='admitted')
    else:
        with AssignmentStore(actor) as store:
            if action in ('done', 'cancelled'):
                store.close(aid, outcome=action, result='Reviewed')
            else:
                store.update(aid, status=action, blocker='Missing input', unblock='Reply needed')
                assert jobs.remove_job(jid)
    assert not HomeInbox().pending()
