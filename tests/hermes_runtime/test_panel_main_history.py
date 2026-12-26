"""The managed Panel pages its durable display history independently of model context."""
import json

import pytest

from hermes_runtime.adapters.main_history import PAGE_BYTES, history_page
from hermes_runtime.sessions import HOME_SESSION_ID as MAIN
from tests.hermes_runtime.test_panel_main_bootstrap import runtime

pytest_plugins = ['tests.hermes_runtime.test_main_schedule_tools']


@pytest.mark.asyncio
async def test_panel_reads_compacted_history_across_tool_only_page(main_home, monkeypatch):
    from hermes_cli.gateway_client import GatewayClient, GatewayRPCError
    from hermes_runtime.standalone.panel_chat import MainChat
    from tui_gateway.contracts.canonical_sessions import CanonicalSnapshot, PanelHistoryResult
    from websockets.asyncio.client import connect
    from websockets.asyncio.server import serve

    home, db = main_home
    db.create_session('unrelated', source='delegate', parent_session_id=MAIN)
    db.append_message('unrelated', 'assistant', 'Another conversation')
    db.append_message(MAIN, 'user', 'Previously archived question')
    db.append_message(MAIN, 'assistant', 'Previously archived answer')
    activity = []
    for i in range(44):
        call = str(i)
        activity.extend([
            {'role': 'assistant', 'content': '', 'tool_calls': [
                {'id': call, 'function': {'name': 'read_file', 'arguments': json.dumps({'path': call})}}]},
            {'role': 'tool', 'tool_call_id': call, 'content': 'a result'},
        ])
    db.append_messages_batch(MAIN, activity)
    db.archive_and_compact(MAIN, [{'role': 'user', 'content': 'Rewound'}, {'role': 'assistant', 'content': 'Also rewound'}])
    db.rewind_to_message(MAIN, db.get_messages(MAIN)[0]['id'])
    for i in range(40):
        db.append_message(MAIN, 'user' if i % 2 == 0 else 'assistant', f'Live turn {i}')
    _authority, owner = runtime(home, db, monkeypatch)

    async def native(socket):
        async for frame in socket:
            request = json.loads(frame)
            response = await owner.dispatch(request)
            if 'result' in response:
                # The generated typed Gateway wire must accept and retain the cursor and ordinals.
                contract = CanonicalSnapshot if request['method'] == 'session.resume' else PanelHistoryResult
                typed = contract.model_validate(response['result'])
                assert typed.history is not None
                assert all(row.history_index is not None for row in typed.messages)
            await socket.send(json.dumps(response))

    async with serve(native, '127.0.0.1', 0) as listener:
        port = listener.sockets[0].getsockname()[1]
        async with connect(f'ws://127.0.0.1:{port}') as socket, GatewayClient(socket) as gateway:
            with pytest.raises(GatewayRPCError, match='permission_denied'):
                await gateway.rpc('panel.history.before', session_id=MAIN)
            chat = MainChat(gateway)
            snapshot = await chat.dispatch({'method': 'session.resume', 'params': {'history_native': True}})
            assert [row['text'] for row in snapshot['messages']] == [f'Live turn {i}' for i in range(40)]
            before = snapshot['history']['before']
            assert snapshot['history']['native'] and snapshot['history']['has_more']
            assert snapshot['history']['total'] == snapshot['messages'][-1]['history_index'] + 1
            append_id = db.append_message(MAIN, 'user', 'Arrived during pagination')
            page = await chat.dispatch({'method': 'panel.history.before',
                                        'params': {'session_id': MAIN, 'before': before}})
            assert page['history']['total'] == append_id + 1
            assert len(page['messages']) > 40
            assert all(row['history_index'] < before for row in page['messages'])
            assert 'Previously archived answer' in {row.get('text') for row in page['messages']}
            assert page['messages'][-1]['args'] == {'path': '43'}
            older = await gateway.rpc('panel.history.before', session_id=MAIN, before=page['history']['before'])
            assert older['history'] == {'native': True, 'total': append_id + 1, 'before': 0, 'has_more': False}
            assert 'Previously archived question' in {row.get('text') for row in older['messages']}
            wire = json.dumps([snapshot, page, older])
            assert all(value not in wire for value in ('Another conversation', 'Rewound', 'Also rewound'))
            with pytest.raises(GatewayRPCError, match='permission_denied'):
                await gateway.rpc('panel.history.before', session_id='unrelated')
    assert len(db.get_messages(MAIN)) == 41


def test_archive_page_measures_encoded_budget_and_makes_progress(main_home):
    home, db = main_home
    for i in range(9):
        db.append_message(MAIN, 'assistant', f'{i} ' + '\U0001f310' * 16_000)
    page = history_page(db, MAIN, home)
    assert 0 < page['history']['before'] < page['history']['total']
    assert page['messages'] and '8 ' in page['messages'][-1]['text'][:2]
    assert len(json.dumps(page).encode()) < PAGE_BYTES + 1024
    older = history_page(db, MAIN, home, before=page['history']['before'])
    assert older['messages'] and older['history']['before'] < page['history']['before']


def test_silent_turn_rows_hidden_in_panel_history_preserving_llm_context(main_home):
    from gateway.response_filters import hide_silent_turn_rows

    home, db = main_home
    before_count = len(db.get_messages(MAIN))
    db.append_message(MAIN, 'user', 'Visible question')
    db.append_message(MAIN, 'assistant', 'Visible answer')
    uid = db.append_message(MAIN, 'user', '[AgentReady event]\n{"source":"agentready"}\n\npoll',
                            display_kind='internal_notification')
    aid_tc = db.append_message(MAIN, 'assistant', '', tool_calls=[
        {'id': 'call-1', 'function': {'name': 'terminal', 'arguments': '{"command":"ls"}'}}])
    tid = db.append_message(MAIN, 'tool', '{"exit_code":2}', tool_call_id='call-1', tool_name='terminal')
    aid_nr = db.append_message(MAIN, 'assistant', 'NO_REPLY')
    db.append_message(MAIN, 'user', 'Follow-up after silent tick')
    # Legacy un-marked bare NO_REPLY is skipped, while prose mentioning NO_REPLY stays visible.
    db.append_message(MAIN, 'assistant', 'NO_REPLY')
    db.append_message(MAIN, 'assistant', 'Prose explaining NO_REPLY behavior stays visible.')

    changed = hide_silent_turn_rows(db, MAIN, [uid, aid_tc, tid, aid_nr])
    assert changed == 4
    # LLM transcript retains active=1 alternation intact across the silent turn.
    assert len(db.get_messages(MAIN)) == before_count + 9

    page = history_page(db, MAIN, home)
    texts = [row.get('text') for row in page['messages']]
    assert 'Visible question' in texts
    assert 'Visible answer' in texts
    assert 'Follow-up after silent tick' in texts
    assert 'Prose explaining NO_REPLY behavior stays visible.' in texts
    assert 'NO_REPLY' not in texts
    assert not any(row.get('role') == 'tool' for row in page['messages'])


def test_panel_turn_runner_silence_buffer_and_interim_filter():
    from types import SimpleNamespace
    from gateway.config import Platform
    from gateway.run_turn_runner import TurnRunner

    published = []
    authority = SimpleNamespace(
        publish_execution=lambda sid, gen, etype, payload: published.append((etype, payload)) or True,
    )
    ctx = SimpleNamespace(
        mute_notification_reply=False,
        streaming_tts_consumer_holder=[None],
        scheduled_heartbeat=False,
        user_config={},
        resolve_display_setting=lambda *_a: False,
        interim_assistant_messages_enabled=True,
        source=SimpleNamespace(platform=Platform.LOCAL, chat_id='agentready_home'),
        _run_still_current=lambda: True,
        progress_queue=None,
        _status_adapter=None,
        _status_thread_metadata=None,
        result_holder=[None],
    )
    runner = SimpleNamespace(config=None, _delivery_adapter_for=lambda _s: None)

    def make_turn():
        published.clear()
        tr = TurnRunner.__new__(TurnRunner)
        tr._runner = runner
        tr._ctx = ctx
        tr._approval_owner = (authority, MAIN, 1)
        tr._panel_silence_buf = []
        tr._panel_silence_passed = False
        _sc, delta_cb, interim_cb, _ = tr._setup_stream_consumer('local')
        return tr, delta_cb, interim_cb

    # Bare "NO" + "_REPLY" is buffered and dropped cleanly; interim "NO_REPLY" is ignored.
    tr, delta_cb, interim_cb = make_turn()
    delta_cb('NO')
    delta_cb('_REPLY')
    interim_cb('NO_REPLY')
    assert published == []
    tr._finish_stream_consumer({'final_response': 'NO_REPLY', 'messages': []}, [], None)
    assert published == []

    # Prefix "NO" followed by " problem" flushes together as normal prose.
    tr, delta_cb, _ = make_turn()
    delta_cb('NO')
    assert published == []
    delta_cb(' problem')
    assert published == [('message.delta', {'text': 'NO problem'})]

    # Single word "No" at stream finish flushes cleanly (not a silence marker).
    tr, delta_cb, _ = make_turn()
    delta_cb('No')
    assert published == []
    tr._finish_stream_consumer({'final_response': 'No', 'messages': []}, [], None)
    assert published == [('message.delta', {'text': 'No'})]


@pytest.mark.asyncio
async def test_resume_in_flight_card_before_turn_commit_preserves_archive_cursor(main_home, monkeypatch):
    from hermes_runtime.standalone.surfaces import decision
    from tui_gateway.contracts.canonical_sessions import CanonicalSnapshot

    home, db = main_home
    authority, connection = runtime(home, db, monkeypatch)
    request = {"id": 1, "method": "session.resume", "params": {"session_id": MAIN, "history_native": True}}
    first = (await connection.dispatch(request))["result"]
    generation = first["execution_generation"]
    authority.executing[MAIN] = generation
    surface = decision({"blocks": [{"component": "Text", "text": "In progress"}], "display_only": True})
    for revision in (1, 2):
        surface[1]["updateComponents"]["revision"] = revision
        authority.publish_execution(MAIN, generation, "surface.update", {"surface": json.loads(json.dumps(surface))})
    authority.publish_execution(MAIN, generation + 1, "surface.update", {"surface": []})
    from gateway.run_turn_progress import publish_worker_tool_event
    for rev in (1, 3, 2):
        assert publish_worker_tool_event(authority, MAIN, generation, {
            "type": "tool.complete", "tool_call_id": str(rev), "name": "todo_list", "args": {}, "is_error": False,
            "result": json.dumps({"todos": [{"content": "Check", "status": "in_progress"}], "revision": rev})})
    result = (await connection.dispatch(request))["result"]
    assert result["history"] == first["history"]
    typed = CanonicalSnapshot.model_validate(result)
    assert len(typed.messages) == len(first["messages"]) + 2
    assert result["messages"][-2]["tool_view"]["revision"] == 3
    assert typed.messages[-1].content["responses"][0]["surface"] == surface


def test_display_results_from_real_history(main_home):
    from hermes_runtime.adapters.tool_views import tool_view
    home, db = main_home
    plan = {"revision": 2, "todos": [{"content": "Check prices", "status": "in_progress", "id": "p"}]}
    calls = [
        ("todo_list", {}, plan),
        ("tool_call", {"calls": [{"name": "todo_list", "arguments": {}}]}, plan),
        ("web_search", {}, {"data": {"web": [{"title": "Source", "url": "https://example.org"},
            {"title": "bad", "url": "javascript:alert(1)"}, {"title": "bad", "url": "https://user:pw@example.org"}]}}),
        ("terminal", {}, {"exit_code": 2, "output": "private output"}),
        ("read_file", {"path": "docs/item.txt"}, {"total_lines": 12, "content": "private output"}),
    ]
    for i, (name, args, result) in enumerate(calls):
        db.append_messages_batch(MAIN, [
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": str(i), "function": {"name": name, "arguments": json.dumps(args)}}]},
            {"role": "tool", "tool_call_id": str(i), "content": json.dumps(result)}])
    page = history_page(db, MAIN, home)
    views = [r.get("tool_view") for r in page["messages"] if r["role"] == "tool"]
    assert views == [tool_view(*call) for call in calls]
    assert [v["kind"] for v in views] == ["plan", "plan", "sources", "command", "file"]
    assert views[0] == views[1]
    assert len(views[2]["items"]) == 1
    assert "private output" not in json.dumps(views)
