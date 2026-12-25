"""Managed BotMode profiles own disjoint data and in-process routing lanes."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import threading

import pytest

from hermes_runtime.adapters import hermes


@pytest.fixture
def shared_homes(tmp_path, monkeypatch):
    root = tmp_path / '.hermes'
    homes = {name: root / 'profiles' / name for name in ('alpha', 'bravo')}
    for name, home in homes.items():
        (home / 'workspace').mkdir(parents=True)
        (home / 'config.yaml').write_text('model:\n  default: ' + name + '-model\n')
        (home / '.env').write_text('ISOLATION_TOKEN=' + name + '-private-fixture\n')
    monkeypatch.setenv('HERMES_HOME', str(root))
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setattr(hermes, '_home', None)
    monkeypatch.setattr(hermes, '_hosted_homes', frozenset())
    monkeypatch.setattr(hermes, '_shared_root', None)
    hermes.activate_profiles(homes.values())
    return root, homes


def test_parallel_scopes_keep_home_keys_model_and_secrets_separate(shared_homes):
    from gateway.run import _profile_runtime_scope
    from agent.secret_scope import get_secret
    from hermes_cli.config import load_config
    from hermes_runtime.sessions import home_session_key

    _, homes = shared_homes
    barrier = threading.Barrier(2)

    def exercise(name):
        with _profile_runtime_scope(homes[name]):
            hermes.activate(homes[name])
            barrier.wait(timeout=20)
            for _ in range(50):
                assert hermes.enabled()
                assert hermes.managed_home() == homes[name]
                assert get_secret('ISOLATION_TOKEN') == name + '-private-fixture'
                assert load_config()['model']['default'] == name + '-model'
                assert home_session_key() == 'agent:' + name + ':agentready:home'
            return home_session_key()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = list(pool.map(exercise, homes))
    assert first != second
    assert not hermes.enabled()
    with pytest.raises(RuntimeError, match='No owned managed profile'):
        hermes.managed_home()


def test_both_profiles_keep_the_same_logical_home_id_in_their_own_sqlite(shared_homes):
    from gateway.run import _profile_runtime_scope
    from hermes_runtime.adapters.state import ensure_home_session, current_home_session_id, state_db_path
    from hermes_state import SessionDB

    _, homes = shared_homes
    for name, home in homes.items():
        with _profile_runtime_scope(home):
            ensure_home_session()
            assert current_home_session_id() == 'agentready_home'
            assert state_db_path() == home / 'state.db'
            db = SessionDB()
            db.append_message('agentready_home', 'user', name + '-private-message')
            db.close()
    for name, home in homes.items():
        with _profile_runtime_scope(home):
            db = SessionDB()
            rows = db.get_messages('agentready_home')
            assert [row['content'] for row in rows] == [name + '-private-message']
            db.close()


def test_unregistered_home_cannot_activate_or_borrow_a_host_profile(shared_homes, tmp_path):
    from gateway.run import _profile_runtime_scope

    foreign = tmp_path / 'foreign'; foreign.mkdir()
    with pytest.raises(RuntimeError, match='not owned'):
        hermes.activate(foreign)
    with _profile_runtime_scope(foreign):
        assert not hermes.enabled()
        with pytest.raises(RuntimeError, match='No owned managed profile'):
            hermes.managed_home()


def test_legacy_single_runtime_keeps_its_existing_home_key(tmp_path, monkeypatch):
    from hermes_runtime.sessions import HOME_SESSION_KEY, home_session_key

    monkeypatch.setattr(hermes, '_home', None)
    monkeypatch.setattr(hermes, '_hosted_homes', frozenset())
    monkeypatch.setattr(hermes, '_shared_root', None)
    hermes.activate(tmp_path)
    assert home_session_key() == HOME_SESSION_KEY
    with pytest.raises(RuntimeError, match='exactly one'):
        hermes.activate(tmp_path / 'different')


@pytest.mark.parametrize('name', ['alpha', 'bravo'])
def test_adapter_completion_route_matches_botmode_store(shared_homes, name):
    from types import SimpleNamespace
    from gateway.config import GatewayConfig, Platform, PlatformConfig
    from gateway.platforms.base import BasePlatformAdapter
    from gateway.run import _profile_runtime_scope
    from gateway.session import SessionSource, SessionStore
    from gateway.session_identity import RoutingIdentity

    root, homes = shared_homes
    source = SessionSource(platform=Platform.TELEGRAM, chat_id='fixture-' + name,
                           user_id='9001', profile=name)
    adapter = SimpleNamespace(config=PlatformConfig(), _canonicalize=lambda src: None,
                              _session_key_profile=lambda src: src.profile)
    store = SessionStore(root / 'sessions', GatewayConfig(multiplex_profiles=True))
    try:
        with _profile_runtime_scope(homes[name]):
            route = store._generate_session_key(source)
            assert route == 'agent:' + name + ':agentready:home'
            assert BasePlatformAdapter._source_session_key(adapter, source) == route
        # Real background ingress starts outside a turn's profile scope.
        source._identity = RoutingIdentity(transport_profile=name, runtime_profile=name,
            authorization_home=homes[name], runtime_home=homes[name])
        assert BasePlatformAdapter._source_session_key(adapter, source) == route
        source._identity = RoutingIdentity(transport_profile='foreign', runtime_profile='foreign',
            authorization_home=root / 'foreign', runtime_home=root / 'foreign')
        assert ':agentready:home' not in BasePlatformAdapter._source_session_key(adapter, source)
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_panel_only_main_binds_each_profile_on_recovery(shared_homes, monkeypatch):
    import hermes_state
    from gateway.config import GatewayConfig
    from gateway.run import GatewayRunner, _profile_runtime_scope
    from gateway.run_runtime import _build_profile_authority
    from gateway.session_authorities import SessionAuthorities
    from hermes_runtime.adapters.main_transport import authorize_source
    from hermes_runtime.adapters.state import ensure_home_session

    root, homes = shared_homes
    monkeypatch.setattr(hermes_state, 'DEFAULT_DB_PATH', hermes_state._IMPORT_DEFAULT_DB_PATH)
    runner = GatewayRunner(GatewayConfig(multiplex_profiles=True, sessions_dir=root / 'sessions'))
    runner._primary_profile_name = 'default'
    runner.session_authorities = SessionAuthorities(root, multiplexed=True)
    runner.session_runtime_descriptor = {'instance_id': 'shared-panel-fixture'}
    try:
        sources = {}
        for name, home in homes.items():
            with _profile_runtime_scope(home):
                ensure_home_session()
            authority = await _build_profile_authority(runner, name, home, register=False)
            live = authority.sessions['agentready_home']
            assert live.route == 'agent:' + name + ':agentready:home'
            assert live.source.profile == name
            sources[name] = live.source
            with _profile_runtime_scope(home):
                assert authorize_source(runner, live.source)
                assert runner.session_store.lookup_by_session_key(live.route).origin == live.source
        assert runner.session_store._db_for_session_id('agentready_home') is None
        for name, home in homes.items():
            with _profile_runtime_scope(home):
                assert runner.session_store._db_for_session_id('agentready_home').db_path == home / 'state.db'
                assert runner.session_store._owner_key_for_session_id('agentready_home') == f'agent:{name}:agentready:home'
        assert sources['alpha'] != sources['bravo']
    finally:
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize("cut", ["live", "lost-ack", "queued", "claimed", "answered", "terminal"])
async def test_new_shared_employee_introduces_itself_once_before_panel_opens(shared_homes, monkeypatch, cut):
    import asyncio
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    import hermes_state
    from gateway.config import GatewayConfig
    from gateway.response_filters import display_kind_for_event
    from gateway.run import GatewayRunner, _profile_runtime_scope
    from gateway.run_runtime import _build_profile_authority
    from gateway.session_authorities import SessionAuthorities
    from gateway.session_controls import AuthorityConnection
    from hermes_cli import gateway_client, gateway_runtime
    from hermes_constants import get_hermes_home
    from hermes_runtime.sessions import HOME_SESSION_ID
    from hermes_runtime.standalone.panel_chat import MainChat, introduce_employee
    from hermes_state_runtime import list_session_admissions

    root, homes = shared_homes
    home = homes['alpha']
    monkeypatch.setattr(hermes_state, 'DEFAULT_DB_PATH', hermes_state._IMPORT_DEFAULT_DB_PATH)

    async def start(instance):
        runner = GatewayRunner(GatewayConfig(multiplex_profiles=True, sessions_dir=root / 'sessions'))
        runner._primary_profile_name = 'default'
        runner.session_authorities = SessionAuthorities(root, multiplexed=True)
        runner.session_runtime_descriptor = {'instance_id': instance}
        authority = await _build_profile_authority(runner, 'alpha', home, register=False)
        connection = AuthorityConnection(authority, SimpleNamespace(write=lambda _frame: True), {
            'user_id': 'fixture-panel', 'provider': 'local', 'profile_id': str(home),
            'instance_id': authority.instance_id, 'native_bootstrap': True})
        monkeypatch.setattr(runner, '_handle_message_with_agent', answer)
        return runner, authority, connection

    submitted = {}
    calls = []
    endpoint = object()
    monkeypatch.setattr(gateway_runtime, 'discover_gateway_endpoint',
                        lambda _: SimpleNamespace(state='ready', endpoint=endpoint))

    class ConnectionAborted(Exception):
        """Stop the first connector after durable submit, before touch."""

    async def rpc(method, **params):
        response = await connection.dispatch({'id': 1, 'method': method, 'params': params})
        assert 'error' not in response, response
        if method == 'prompt.submit':
            submitted.update(params)
            if cut == 'lost-ack' and authority.instance_id == 'first':
                raise ConnectionAborted
        return response['result']

    @asynccontextmanager
    async def connect(target):
        assert target is endpoint
        yield SimpleNamespace(rpc=rpc)

    greeting = 'Hello, I can help you get started.'

    async def answer(event, _source, _route, _generation):
        calls.append(event.text)
        assert get_hermes_home() == home
        assert 'your first turn' in event.text
        authority.db.append_message(HOME_SESSION_ID, 'user', event.text, display_kind=display_kind_for_event(event))
        authority.db.append_message(HOME_SESSION_ID, 'assistant', greeting)
        return greeting

    monkeypatch.setattr(gateway_client, 'connect_gateway', connect)
    runner, authority, connection = await start('first')
    panel = {'environment_id': 'env_fixture', 'introduction_locale': 'en'}
    try:
        with _profile_runtime_scope(home):
            from hermes_state_runtime import claim_session_input, settle_session_input

            marker = home / 'panel-introduction-admitted'
            if cut == 'live':
                await introduce_employee(home, panel)
                await asyncio.wait_for(authority.sessions[HOME_SESSION_ID].task, timeout=5)
                marker.unlink()
            else:
                # Quiesce before claim, then advance only to the desired durable boundary.
                monkeypatch.setattr(authority, '_schedule', lambda ref: None)
                if cut == 'lost-ack':
                    with pytest.raises(ConnectionAborted):
                        await introduce_employee(home, panel)
                    assert not marker.exists()
                else:
                    await introduce_employee(home, panel)
                    assert marker.exists()
                pending = await MainChat(SimpleNamespace(rpc=rpc)).snapshot()
                assert not pending["messages"]
                assert len(pending["pending"]) == 1
                if cut in ('claimed', 'answered', 'terminal'):
                    row = claim_session_input(authority.db, epoch=authority.epoch, session_id=HOME_SESSION_ID)
                    authority.db.append_message(HOME_SESSION_ID, 'user', submitted['text'], display_kind='hidden')
                    if cut != 'claimed':
                        authority.db.append_message(HOME_SESSION_ID, 'assistant', greeting)
                    if cut == 'terminal':
                        settle_session_input(authority.db, epoch=authority.epoch, admission_id=row['admission_id'],
                                             generation=row['generation'], outcome='completed')
                epoch = authority.epoch
                await connection.close()
                runner.session_store.close_all_db_handles()
                runner, authority, connection = await start('second')
                assert authority.epoch > epoch
                live = authority.sessions[HOME_SESSION_ID]
                verdict = await authority.recover_native_sessions([(HOME_SESSION_ID, live.source, None)])
                unknown = cut in ('claimed', 'answered')
                assert verdict[HOME_SESSION_ID] == ('unknown_execution' if unknown else 'ready')
                if live.task:
                    await asyncio.wait_for(live.task, timeout=5)

            await introduce_employee(home, panel)
            await rpc('session.resume', session_id=HOME_SESSION_ID)
            await rpc('prompt.submit', **submitted)
            if task := authority.sessions[HOME_SESSION_ID].task:
                await asyncio.wait_for(task, timeout=5)
            conflict = await connection.dispatch({'id': 2, 'method': 'prompt.submit',
                                                  'params': {**submitted, 'text': 'Changed greeting'}})
            assert 'admission_conflict' in str(conflict['error'])
            rows = list_session_admissions(authority.db, session_id=HOME_SESSION_ID, pending_only=False)
            assert len(rows) == 1 and rows[0]['request_id'] == 'agentsee-introduction:env_fixture'
            assert rows[0]['status'] == ('unknown' if cut in ('claimed', 'answered') else 'terminal')
            if rows[0]['status'] == 'terminal':
                assert rows[0]['outcome'] == 'completed'
            assert len(calls) == int(cut in ('live', 'queued', 'lost-ack'))
            snapshot = await MainChat(SimpleNamespace(rpc=rpc)).snapshot()
            expected = [] if cut == 'claimed' else [('assistant', greeting)]
            assert [(row['role'], row['text']) for row in snapshot['messages']] == expected
    finally:
        await connection.close()
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_shared_gateway_polls_only_enabled_mail_and_admits_to_own_profile(shared_homes, monkeypatch):
    import base64
    import json
    import sqlite3
    from types import SimpleNamespace

    import hermes_state
    from gateway.config import GatewayConfig
    from gateway.run import GatewayRunner, _profile_runtime_scope
    from gateway.run_runtime import _build_profile_authority, _stop_profile_mail, publish_gateway_runtime_ready
    from gateway.runtime_ownership import ProfileOwnership
    from gateway.session_authorities import SessionAuthorities
    from hermes_runtime.adapters.state import ensure_home_session
    from hermes_runtime.workspace.service import Workspace
    from tests.hermes_runtime.test_workspace_native import SECRET, connection
    from tests.waiting import async_wait_until

    root, homes = shared_homes
    monkeypatch.setattr(hermes_state, 'DEFAULT_DB_PATH', hermes_state._IMPORT_DEFAULT_DB_PATH)
    ownership = ProfileOwnership()
    monkeypatch.setattr('gateway.runtime_ownership.process_ownership', ownership)
    ownership.reserve(homes.values())
    runner = GatewayRunner(GatewayConfig(multiplex_profiles=True, sessions_dir=root / 'sessions'))
    runner._primary_profile_name = 'default'
    runner.session_authorities = SessionAuthorities(root, multiplexed=True)
    runner.session_runtime_descriptor = {'instance_id': 'shared-mail-fixture'}
    runner.session_api = SimpleNamespace(task=SimpleNamespace(done=lambda: False))
    runner._running = True
    requests = []
    disabled_checked = threading.Event()
    from hermes_runtime.standalone.workspace import poll

    def track_poll(home, *args, **kwargs):
        result = poll(home, *args, **kwargs)
        if home == homes['bravo']:
            disabled_checked.set()
        return result

    def fetch(_home, program, request):
        requests.append(request['credential']['username'])
        assert program == 'sandbox_mail' and request['operation'] == 'incoming'
        return {'messages': [{'uid': 27, 'format': 'text-v1', 'attachments': [],
            'internalDate': '06-Nov-2026 08:00:00 +0000',
            'raw': base64.b64encode(b'From: lead@example.invalid\r\nSubject: Synthetic\r\n\r\nBody').decode()}],
            'cursor': {'validity': '7', 'uid': 27}}

    monkeypatch.setattr('hermes_runtime.workspace.transport.poll_request', fetch)
    monkeypatch.setattr('hermes_runtime.standalone.workspace.poll', track_poll)
    monkeypatch.setattr('tools.terminal_tool.ensure_task_env', lambda *_: pytest.fail('Mail must not access the sandbox'))
    authorities = {}
    try:
        for name, home in homes.items():
            (home / 'config.yaml').write_text('autonomous:\n  workspace:\n    native: true\n')
            Workspace(home).store.upsert(connection(proactive=name == 'alpha', senderPolicy='all'),
                                         {**SECRET, 'username': name + '@example.invalid'})
            with _profile_runtime_scope(home):
                ensure_home_session()
            authorities[name] = await _build_profile_authority(runner, name, home, register=False)
        publish_gateway_runtime_ready(runner)
        alpha_cursor = homes['alpha'] / 'autonomous' / 'workspace-cursors.json'
        await async_wait_until(lambda: alpha_cursor.is_file() and disabled_checked.is_set(), timeout=10)
        for authority in authorities.values():
            assert getattr(authority, '_workspace_mail', None) is not None
            assert await _stop_profile_mail(authority, 5)
        assert requests == ['alpha@example.invalid']
        with sqlite3.connect(homes['alpha'] / 'state.db') as con:
            event, = con.execute('SELECT event_json FROM async_delegations').fetchall()
        event = json.loads(event[0])
        assert event['session_key'] == 'agent:alpha:agentready:home'
        scheduled = []
        monkeypatch.setattr(authorities['alpha'], '_schedule', scheduled.append)
        from gateway.run import _format_gateway_process_notification
        assert await runner._deliver_completion_notification(_format_gateway_process_notification(event), event) is True
        with sqlite3.connect(homes['alpha'] / 'state.db') as con:
            assert con.execute("SELECT status FROM session_admissions WHERE principal_id LIKE 'automation:%'").fetchall() == [('queued',)]
        assert [(ref.profile_id, ref.session_id) for ref in scheduled] == [(str(homes['alpha']), 'agentready_home')]
        with sqlite3.connect(homes['bravo'] / 'state.db') as con:
            assert con.execute('SELECT count(*) FROM session_admissions').fetchone() == (0,)
        assert not (homes['bravo'] / 'autonomous' / 'workspace-cursors.json').exists()
    finally:
        for authority in authorities.values():
            await _stop_profile_mail(authority, 5)
        runner.session_store.close_all_db_handles()
        ownership.close()


@pytest.mark.asyncio
async def test_shared_profile_host_bootstraps_newly_reserved_home(tmp_path, monkeypatch):
    import hermes_state
    from gateway.config import GatewayConfig
    from gateway.run import GatewayRunner, _profile_runtime_scope
    from gateway.run_runtime import _build_profile_authority
    from gateway.runtime_ownership import ProfileOwnership
    from gateway.session_authorities import SessionAuthorities
    from hermes_runtime.adapters.state import current_home_session_id

    root = tmp_path / '.hermes'
    root.mkdir()
    monkeypatch.setenv('HERMES_HOME', str(root))
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setattr(hermes, '_home', None)
    monkeypatch.setattr(hermes, '_hosted_homes', frozenset())
    monkeypatch.setattr(hermes, '_shared_root', None)
    monkeypatch.setattr(hermes_state, 'DEFAULT_DB_PATH', hermes_state._IMPORT_DEFAULT_DB_PATH)
    ownership = ProfileOwnership()
    monkeypatch.setattr('gateway.runtime_ownership.process_ownership', ownership)
    hermes.activate_profile_host(root)
    runner = GatewayRunner(GatewayConfig(multiplex_profiles=True, sessions_dir=root / 'sessions'))
    runner._primary_profile_name = 'default'
    runner.session_authorities = SessionAuthorities(root, multiplexed=True)
    runner.session_runtime_descriptor = {'instance_id': 'shared-hot-add-fixture'}
    try:
        for name in ('alpha', 'bravo'):
            home = root / 'profiles' / name
            home.mkdir(parents=True)
            (home / 'config.yaml').write_text('model: {}\n')
            assert not hermes.owns_home(home)
            ownership.reserve([home])
            assert hermes.owns_home(home) and not hermes.owns_home(root)
            authority = await _build_profile_authority(runner, name, home, register=False)
            assert authority.sessions['agentready_home'].route == f'agent:{name}:agentready:home'
            with _profile_runtime_scope(home):
                assert current_home_session_id() == 'agentready_home'
        assert runner.session_authorities.for_home(root / 'profiles' / 'alpha') is not authority
    finally:
        runner.session_store.close_all_db_handles()
        ownership.close()


@pytest.mark.asyncio
async def test_profile_panel_connector_uses_own_home_and_credential(shared_homes, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from agent.secret_scope import get_secret
    from gateway.run_runtime import _start_profile_panel, _stop_profile_panel
    from hermes_runtime.standalone import panel

    _, homes = shared_homes
    runner = SimpleNamespace(config=SimpleNamespace(multiplex_profiles=True), _draining=False,
                             session_runtime_descriptor={'state': 'ready'})
    authorities = [SimpleNamespace(profile_id=str(home), runner=runner) for home in homes.values()]
    seen = {}
    connected = asyncio.Event()
    blocking = asyncio.Event()

    async def worker(home):
        seen[home.name] = hermes.managed_home(), get_secret('HERMES_PANEL_CREDENTIAL')
        if len(seen) == len(homes):
            connected.set()
        await blocking.wait()

    monkeypatch.setattr(panel, 'worker', worker)
    for name, home in homes.items():
        (home / 'config.yaml').write_text(f'autonomous:\n  panel:\n    url: https://fixture.invalid\n    environment_id: {name}\n')
        (home / '.env').write_text(f'HERMES_PANEL_CREDENTIAL={name}-fixture\n')
    try:
        for authority in authorities:
            _start_profile_panel(authority)
        await asyncio.wait_for(connected.wait(), timeout=5)
        assert seen == {name: (home, name + '-fixture') for name, home in homes.items()}
    finally:
        for authority in authorities:
            await _stop_profile_panel(authority)


@pytest.mark.asyncio
async def test_shared_gateway_keeps_existing_transport_and_legacy_route(shared_homes, monkeypatch):
    from datetime import UTC, datetime
    import json

    import hermes_state
    from gateway.config import GatewayConfig, Platform
    from gateway.run import GatewayRunner, _profile_runtime_scope
    from gateway.run_runtime import _build_profile_authority
    from gateway.session import SessionEntry, SessionSource
    from gateway.session_authorities import SessionAuthorities
    from hermes_runtime.adapters.state import ensure_home_session, main_gateway_origin
    from hermes_runtime.sessions import HOME_SESSION_ID, HOME_SESSION_KEY

    root, homes = shared_homes
    home = homes['alpha']
    (root / 'config.yaml').write_text('gateway:\n  multiplex_profiles: true\n')
    monkeypatch.setattr(hermes_state, 'DEFAULT_DB_PATH', hermes_state._IMPORT_DEFAULT_DB_PATH)
    runner = GatewayRunner(GatewayConfig(multiplex_profiles=True, sessions_dir=root / 'sessions'))
    runner.session_authorities = SessionAuthorities(root, multiplexed=True)
    runner.session_runtime_descriptor = {'instance_id': 'shared-legacy-fixture'}
    timestamp = datetime.now(UTC)
    origin = SessionSource(platform=Platform.TELEGRAM, chat_id='42', chat_type='dm', user_id='42')
    existing = SessionEntry(HOME_SESSION_KEY, HOME_SESSION_ID, timestamp, timestamp,
                            origin=origin, platform=origin.platform, display_name='Existing main')
    legacy = json.dumps(existing.to_dict())
    try:
        with _profile_runtime_scope(home):
            ensure_home_session()
            db = runner.session_store._db
            db.save_gateway_routing_entry(HOME_SESSION_KEY, legacy, scope='/root/.hermes/sessions')
        authority = await _build_profile_authority(runner, 'alpha', home, register=False)
        from hermes_runtime.adapters.main_transport import bootstrap_main
        with _profile_runtime_scope(home):
            entry = bootstrap_main(authority)
            assert entry.session_key == 'agent:alpha:agentready:home'
            assert entry.session_id == HOME_SESSION_ID
            assert entry.origin.to_dict() == {**origin.to_dict(), 'profile': 'alpha'}
            assert entry.display_name == 'Existing main'
            assert main_gateway_origin()['session_key'] == 'agent:alpha:agentready:home'
            assert main_gateway_origin()['profile'] == 'alpha'
        with _profile_runtime_scope(homes['bravo']):
            assert main_gateway_origin() == {}
        monkeypatch.setattr(hermes, '_hosted_homes', frozenset())
        monkeypatch.setattr(hermes, '_home', home)
        with _profile_runtime_scope(home):
            assert main_gateway_origin()['session_key'] == 'agent:alpha:agentready:home'
            assert authority.db.load_gateway_routing_entries(scope='/root/.hermes/sessions') == {HOME_SESSION_KEY: legacy}
    finally:
        runner.session_store.close_all_db_handles()


def test_shared_kubernetes_desktop_reuses_its_existing_sandbox_identity(shared_homes):
    from gateway.run import _profile_runtime_scope
    from tools.bot_desktop.runtime import _profile_name

    _, homes = shared_homes
    for home in homes.values():
        (home / 'config.yaml').write_text('terminal:\n  backend: kubernetes\n')
        with _profile_runtime_scope(home):
            assert _profile_name() == 'default'


@pytest.mark.asyncio
async def test_desktop_rfb_opens_under_its_own_terminal_policy(shared_homes, monkeypatch):
    from hermes_cli.web_routers import display
    from hermes_constants import get_hermes_home
    from tools.bot_desktop import runtime
    from tools.terminal_scope import terminal_env

    root, homes = shared_homes
    home = homes['alpha']
    (home / 'config.yaml').write_text('terminal:\n  backend: kubernetes\n')
    relay = object()

    def open_stream():
        assert get_hermes_home() == home
        assert terminal_env('TERMINAL_ENV') == 'kubernetes'
        return relay

    async def relay_io(opened):
        assert opened is relay
        return None, None, relay

    monkeypatch.setattr(runtime, 'sandbox_screen_running', lambda: True)
    monkeypatch.setattr(runtime, 'open_rfb_stream', open_stream)
    monkeypatch.setattr(display, '_relay_io', relay_io)
    assert await display._open_rfb(home) == (None, None, relay)
    assert get_hermes_home() == root


@pytest.mark.asyncio
async def test_panel_turn_restores_admitted_telegram_owner_before_dispatch(shared_homes, monkeypatch):
    from types import SimpleNamespace
    from gateway.config import GatewayConfig, Platform
    from gateway.run import GatewayRunner, _profile_runtime_scope
    from gateway.session import SessionSource
    from gateway.session_contract import SessionRef
    from gateway.session_ingress import execute_admission
    from gateway.session_authorities import SessionAuthorities
    from hermes_constants import get_hermes_home
    from hermes_runtime.sessions import HOME_SESSION_ID, home_session_key

    root, homes = shared_homes
    home = homes['alpha']
    (home / '.env').write_text('TELEGRAM_ALLOWED_USERS=42\n')
    runner = GatewayRunner(GatewayConfig(multiplex_profiles=True, sessions_dir=root / 'sessions'))
    runner._primary_profile_name = 'default'
    runner.config._runtime_profile_homes = (('default', root), ('alpha', home))
    runner.session_authorities = SessionAuthorities(root, multiplexed=True)
    runner.session_authorities.add(home, None, name='alpha')
    source = SessionSource(platform=Platform.TELEGRAM, chat_id='42', chat_type='dm', user_id='42', profile='alpha')
    from unittest.mock import MagicMock
    adapter = MagicMock()
    runner._profile_adapters = {'alpha': {Platform.TELEGRAM: adapter}}
    runner._native_transport_homes = {'alpha': home}
    touched = []

    async def handle(event):
        assert get_hermes_home() == home
        assert event.source is not source
        assert runner._is_user_authorized_for_source(event.source)
        assert not event.internal
        touched.append(event.text)

    monkeypatch.setattr(runner, '_handle_message', handle)
    with _profile_runtime_scope(home):
        route = home_session_key()
    authority = SimpleNamespace(runner=runner, profile_id=str(home),
        sessions={HOME_SESSION_ID: SimpleNamespace(source=source, route=route)},
        native_waiters=set(), pending_results={}, pending_deliveries={})
    runner.session_authorities.replace(home, authority)
    origin = {'source': {**source.to_dict(), 'is_bot': False}, 'provenance': {
        'transport_home': str(home), 'runtime_home': str(home), 'transport_profile': 'alpha',
        'platform': 'telegram', 'connector': 'adapter:telegram:alpha'}}
    row = {'admission_id': 'fixture-panel', 'payload': {'text': 'fixture', 'native_origin_v1': origin}}
    try:
        await execute_admission(authority, SessionRef(str(home), HOME_SESSION_ID), row)
        assert touched == ['fixture']
    finally:
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_startup_recovers_each_pending_home_in_its_own_profile(shared_homes, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    import hermes_state
    from gateway.config import GatewayConfig
    from gateway.run import GatewayRunner
    from gateway.run_runtime import _build_profile_authority, recover_gateway_native_sessions
    from gateway.session_authorities import SessionAuthorities, owner_scope
    from gateway.session_controls import AuthorityConnection
    from hermes_runtime.sessions import HOME_SESSION_ID

    root, homes = shared_homes
    monkeypatch.setattr(hermes_state, 'DEFAULT_DB_PATH', hermes_state._IMPORT_DEFAULT_DB_PATH)
    runner = GatewayRunner(GatewayConfig(multiplex_profiles=True, sessions_dir=root / 'sessions'))
    runner._primary_profile_name = 'default'
    runner.session_authorities = SessionAuthorities(root, multiplexed=True)
    runner.session_runtime_descriptor = {'instance_id': 'shared-recovery'}
    monkeypatch.setattr('gateway.session_hosted_service.ensure_hosted_service', AsyncMock())
    scheduled = []
    try:
        for name, home in homes.items():
            authority = await _build_profile_authority(runner, name, home, register=False)
            monkeypatch.setattr(authority, '_schedule', scheduled.append)
            with owner_scope(authority):
                connection = AuthorityConnection(authority, SimpleNamespace(write=lambda frame: True), {
                    'user_id': 'fixture-panel', 'provider': 'local', 'profile_id': str(home),
                    'instance_id': authority.instance_id, 'native_bootstrap': True})
                resumed = await connection.dispatch({'id': 0, 'method': 'session.resume',
                                                     'params': {'session_id': HOME_SESSION_ID}})
                assert 'error' not in resumed, resumed
                result = await connection.dispatch({'id': 1, 'method': 'prompt.submit', 'params': {
                    'session_id': HOME_SESSION_ID, 'submission_id': 'pending', 'text': name}})
                assert 'error' not in result, result
        scheduled.clear()
        assert await recover_gateway_native_sessions(runner) == {HOME_SESSION_ID: 'ready'}
        assert sorted(ref.profile_id for ref in scheduled) == sorted(map(str, homes.values()))
        for ref in scheduled:
            authority = runner.session_authorities.require(Path(ref.profile_id))
            with owner_scope(authority):
                row, _ = await authority._claim_next(ref, authority.sessions[ref.session_id])
                assert row['payload']['text'] == Path(ref.profile_id).name
    finally:
        runner.session_store.close_all_db_handles()
