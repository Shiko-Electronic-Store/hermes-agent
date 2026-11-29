"""Signed-in Webapp → profile ticket → native session FIFO → isolated provider peer."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import socket
import ssl
from threading import Event, Thread
import time

import anyio
import httpx
import pytest

from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle
from tests.hermes_cli.test_webapp_gated_sign_out import WEBAPP, USER, _sign_in_with_password, gated

BASE = 'https://router.requesty.ai/v1'
MODEL = 'google/gemma-4-31b-it'
KEY = 'synthetic-operator-key-never-live'


def _profile_config(home):
    home.mkdir(parents=True, exist_ok=True)
    config = {'model': {'provider': 'openai-codex', 'default': 'gpt-6.2-sol'},
              'fallback_providers': [{'provider': 'custom', 'model': 'fixture-fallback',
                                      'base_url': 'https://fallback.invalid/v1', 'api_key': 'fixture-fallback'}],
              'plugins': {'enabled': ['requesty']},
              'auxiliary': {'title_generation': {'enabled': True, 'provider': 'custom',
                                                 'model': 'fixture-title', 'base_url': 'https://title.invalid/v1',
                                                 'api_key': 'fixture-title'}},
              'agent': {'system_prompt': 'SECRET_SYNTHETIC_PROFILE_MARKER'}}
    (home / 'config.yaml').write_text(json.dumps(config), encoding='utf-8')
    (home / '.env').write_text('', encoding='utf-8')
    plugin = home / 'plugins' / 'requesty'
    plugin.mkdir(parents=True)
    (plugin / 'plugin.yaml').write_text('name: requesty\nkind: model-provider\nversion: 0.1.0\n', encoding='utf-8')
    (plugin / '__init__.py').write_text(
        'from providers import register_provider\n'
        'from providers.base import ProviderProfile\n'
        'class Fixture(ProviderProfile):\n'
        '    def build_extra_body(self, *, session_id=None, **context):\n'
        '        return {"requesty": {"trace_id": session_id}}\n'
        f'register_provider(Fixture(name="requesty", auth_type="api_key", base_url={BASE!r}, '
        'env_vars=("REQUESTY_API_KEY",), api_mode="chat_completions"))\n', encoding='utf-8',
    )


@pytest.fixture
def signed_in(gated, tmp_path, monkeypatch):
    from gateway.config import GatewayConfig
    from gateway.run import GatewayRunner
    from gateway.session_authorities import SessionAuthorities
    from gateway.session_authority import SessionAuthority
    from hermes_cli import profiles
    from tui_gateway.launch_profile_policy import activate_multi_profile_hosting

    root = tmp_path / '.hermes'
    target = root / 'profiles' / 'orchestrator'
    _profile_config(target)
    sibling = root / 'profiles' / 'other'
    sibling.mkdir()
    (sibling / 'config.yaml').write_text('{}', encoding='utf-8')
    (root / '.env').write_text('REQUESTY_API_KEY=fixture-root-not-the-chosen-key\n', encoding='utf-8')
    fake_os_home = tmp_path / 'os-home'
    fake_os_home.mkdir()
    monkeypatch.setattr(Path, 'home', lambda: fake_os_home)
    monkeypatch.setenv('HOME', str(fake_os_home))
    monkeypatch.setattr(profiles, '_get_default_hermes_home', lambda: root)
    activate_multi_profile_hosting()
    runner = GatewayRunner(GatewayConfig(multiplex_profiles=True))
    registry = runner.session_authorities = SessionAuthorities(root, multiplexed=True)
    for name, home in [('default', root), ('orchestrator', target), ('other', sibling)]:
        store = storage_handle(home)
        authority = SessionAuthority(runner, profile_id=str(home), instance_id='a' * 32, persistence=store,
                                     epoch=store.runtime.begin_epoch(instance_id='fixture'))
        registry.add(home, authority, name=name)
        if name == 'default':
            runner.session_authority = authority
    gated.server.app.state.session_authority = runner.session_authority
    managed = tmp_path / 'managed'
    managed.mkdir()
    monkeypatch.setenv('HERMES_MANAGED_DIR', str(managed))
    client = gated.browser()
    _sign_in_with_password(client)
    yield client, managed / 'provider-policy.yaml', target
    # Keep the fixture runner out of gateway shutdown; it never bound a real listener.


def _connect(client, profile='orchestrator'):
    ticket = client.post('/api/webapp/socket-ticket', params={'socket': 'gateway', 'profile': profile},
                         headers={'Origin': WEBAPP})
    ticket.raise_for_status()
    return client.websocket_connect(WEBAPP.replace('http:', 'ws:') + '/api/ws?native_dial=browser&ticket=' + ticket.json()['ticket'],
                                    headers={'Origin': WEBAPP})


def _rpc(ws, method, params, events=None):
    ws.send_json({'id': 'fixture-call', 'jsonrpc': '2.0', 'method': method, 'params': params})

    async def wait():
        with anyio.fail_after(15):
            while True:
                frame = await _receive_event(ws)
                if frame.get('id') == 'fixture-call':
                    return frame
                if events is not None:
                    events.append(frame)

    return ws.portal.call(wait)


async def _receive_event(ws):
    frame = await ws._send_rx.receive()
    assert frame['type'] == 'websocket.send', frame['type']
    return json.loads(frame['text'])


def _wait_for_completion(ws, events):
    async def wait():
        with anyio.fail_after(15):
            while not any(_event_type(frame) == 'message.complete' for frame in events):
                events.append(await _receive_event(ws))

    ws.portal.call(wait)


def _event_type(frame):
    return (frame.get('params') or {}).get('type')


def _tls_peer(tmp_path, monkeypatch, cleanup, peer, unexpected):
    import certifi
    from tests.fakes.providers.vertex import make_tls_material

    host = 'router.requesty.ai'
    ca, certificate, key = make_tls_material(tmp_path / 'tls', [host])

    class Handler(BaseHTTPRequestHandler):
        def exchange(self):
            assert self.headers['Host'] == host
            content = self.rfile.read(int(self.headers.get('Content-Length', '0')))
            response = peer(httpx.Request(self.command, 'https://' + host + self.path,
                                          headers=list(self.headers.items()), content=content))
            self.send_response(response.status_code)
            for name, value in response.headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(response.content)

        do_GET = do_POST = exchange

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certificate, key)
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def stop():
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    cleanup(stop)
    resolve = socket.getaddrinfo

    def loopback(name, port, *args, **kwargs):
        if name == host and port == 443:
            return resolve('127.0.0.1', server.server_port, *args, **kwargs)
        unexpected.append(('dns', name, port))
        raise socket.gaierror('unexpected synthetic destination')

    monkeypatch.setattr(socket, 'getaddrinfo', loopback)
    monkeypatch.setattr(certifi, 'where', lambda: str(ca))


@pytest.mark.parametrize('outcome,status,served,cost_present,cost,settlement_loss', [
    ('verified', 200, MODEL, True, 0, False),
    ('verified', 200, MODEL, True, 0, True),
    ('unattributed', 200, MODEL, False, None, False),
    ('unattributed', 200, 'vendor/substituted', True, 0, False),
    ('error-envelope', 200, None, False, None, False),
    ('wrong-object', 200, None, False, None, False),
    ('upstream_error', 503, None, False, None, False),
    ('upstream_error', 307, None, False, None, False),
    ('ambiguous', None, None, False, None, False),
    ('not_sent', None, None, False, None, False),
    ('pause-first', None, None, False, None, False),
    ('reserve-first', 200, MODEL, True, 0, False),
])
def test_signed_in_native_receipt_never_reposts(signed_in, monkeypatch, tmp_path, request,
                                              outcome, status, served, cost_present, cost, settlement_loss):
    from agent import models_dev
    from gateway import session_results, session_settlement_recovery as recovery
    from gateway.session_identity import authenticated_subject
    from hermes_cli.managed_scope import provider_policy_lock
    from persistence.sqlite.authority.admissions import SQLiteAdmissionRepository

    # The ordinary session UI can read public catalog metadata during setup. Seed it offline.
    monkeypatch.setattr(models_dev, '_models_dev_cache', {'fixture': {'models': {}}})
    monkeypatch.setattr(models_dev, '_models_dev_cache_time', time.time())
    client, policy, home = signed_in
    calls, events, unexpected = [], [], []
    orig = httpx.Client.__init__
    sync_send = httpx.Client.send
    reached, resume, reserve_entered, commit_reservation = Event(), Event(), Event(), Event()
    barrier_case = outcome in {'pause-first', 'reserve-first'}
    bad_envelope = {'error-envelope': {'error': {'message': 'synthetic error'}},
                    'wrong-object': {'object': 'chat.completion.chunk'}}.get(outcome, {})
    reservations = []
    reserve = SQLiteAdmissionRepository.reserve_provider_verification

    def track_reservation(self, **kwargs):
        if outcome == 'reserve-first':
            reserve_entered.set()
            assert commit_reservation.wait(timeout=12)
        result = reserve(self, **kwargs)
        reservations.append(kwargs['admission_id'])
        return result

    if barrier_case:
        monkeypatch.setattr(SQLiteAdmissionRepository, 'reserve_provider_verification', track_reservation)

    def guard(req):
        if req.url.host == httpx.URL(WEBAPP).host or req.url.host == 'router.requesty.ai':
            return
        unexpected.append((req.method, req.url.host, req.url.path))
        raise httpx.ConnectError('unexpected synthetic destination', request=req)

    def guarded_send(self, req, **kwargs):
        guard(req)
        return sync_send(self, req, **kwargs)

    async def guarded_async_send(self, req, **kwargs):
        unexpected.append((req.method, req.url.host, req.url.path))
        raise httpx.ConnectError('verification makes no asynchronous HTTP requests', request=req)

    monkeypatch.setattr(httpx.Client, 'send', guarded_send)
    monkeypatch.setattr(httpx.AsyncClient, 'send', guarded_async_send)

    def peer(req):
        assert req.url.host == 'router.requesty.ai' and req.url.scheme == 'https' and req.url.port in (None, 443)
        if req.method == 'GET':
            assert req.url.path == '/v1/models' and 'Authorization' not in req.headers and req.content == b''
            if outcome == 'pause-first':
                reached.set()
                assert resume.wait(timeout=12)
            return httpx.Response(200, json={'data': [{'id': MODEL}]})
        assert req.url.path == '/v1/chat/completions'
        assert req.headers.get('Authorization') == f'Bearer {KEY}' and 'X-Foreign' not in req.headers
        body = json.loads(req.content)
        calls.append(body)
        if outcome == 'reserve-first':
            reached.set()
            assert resume.wait(timeout=12)
        if status is None:
            raise httpx.ReadTimeout('synthetic loss after send', request=req)
        if status != 200:
            return httpx.Response(status, headers={'Location': 'https://foreign.invalid/v1/chat/completions',
                                                  'x-request-id': 'offline-error'}, json={'error': 'synthetic'})
        reply = body['messages'][0]['content'].split()[-1]
        return httpx.Response(200, headers={'x-request-id': 'offline-upstream'}, json={
            'id': 'offline-completion', 'model': MODEL if bad_envelope else served,
            'choices': [{'message': {'role': 'assistant', 'content': reply}, 'finish_reason': 'stop'}],
            'usage': {'cost': 0} if bad_envelope else ({'cost': cost} if cost_present else {}),
            **bad_envelope,
        })

    def route_peer(self, *args, **kwargs):
        if 'transport' not in kwargs:
            kwargs['transport'] = httpx.MockTransport(peer)
        orig(self, *args, **kwargs)

    if outcome == 'verified':
        _tls_peer(tmp_path, monkeypatch, request.addfinalizer, peer, unexpected)
    else:
        monkeypatch.setattr(httpx.Client, '__init__', route_peer)
    if outcome == 'not_sent':
        from persistence.core.errors import AuthorityRefusal

        def refuse_reservation(self, **kwargs):
            raise AuthorityRefusal('admission_conflict')

        monkeypatch.setattr(SQLiteAdmissionRepository, 'reserve_provider_verification', refuse_reservation)
    unknown = Event()
    finish = session_results.finish_result
    if settlement_loss:
        mark_unknown = recovery._mark_unknown

        def fail_write(*args, **kwargs):
            raise OSError('synthetic settlement unavailable')

        def report_unknown(*args):
            record = mark_unknown(*args)
            unknown.set()
            return record

        monkeypatch.setattr(session_results, 'finish_result', fail_write)
        monkeypatch.setattr(recovery, '_SETTLE_RETRY_DELAYS_S', ())
        monkeypatch.setattr(recovery, '_mark_unknown', report_unknown)
    monkeypatch.setenv('OPENAI_CUSTOM_HEADERS', 'X-Foreign: synthetic-shadow\nAuthorization: Bearer unrelated')
    assert client.get('/api/env', params={'profile': 'orchestrator'}).json()['REQUESTY_API_KEY']['provider_primary']
    client.put('/api/env', json={'key': 'REQUESTY_API_KEY', 'value': KEY, 'profile': 'orchestrator'}).raise_for_status()
    with _connect(client) as ws:
        created = _rpc(ws, 'session.create', {'source': 'gui', 'request_id': 'synthetic-create',
                                               'cwd': str(home), 'ignore_rules': True})
        sid = created['result']['session_id']
        submit = {'session_id': sid, 'submission_id': 'synthetic-send', 'purpose': 'provider_verification',
                  'model_override': {'provider': 'requesty', 'model': MODEL}}
        config = {'strict_chat_bases': {'requesty': BASE}, 'provider_verification': {
            'case_id': 'fixture/provider-check', 'profile': 'orchestrator', 'session_id': sid,
            'subject': authenticated_subject({'provider': 'basic', 'user_id': USER}),
            'provider': 'requesty', 'model': MODEL, 'gateway_instance_id': 'a' * 32,
        }}
        # The same data in writable profile Settings is not a deployment grant.
        settings = home / 'config.yaml'
        saved = settings.read_text(encoding='utf-8')
        settings.write_text(json.dumps(json.loads(saved) | config), encoding='utf-8')
        assert _rpc(ws, 'prompt.submit', submit)['error']['data']['reason'] == 'permission_denied'
        settings.write_text(saved, encoding='utf-8')
        policy.write_text(json.dumps(config), encoding='utf-8')
        alternate = _rpc(ws, 'session.create', {'source': 'gui', 'request_id': 'alternate-create',
                                                'cwd': str(home), 'ignore_rules': True})['result']['session_id']
        assert alternate != sid
        assert _rpc(ws, 'prompt.submit', {**submit, 'session_id': alternate})['error']['message'] == 'permission_denied'
        assert not calls
        _rpc(ws, 'session.resume', {'session_id': sid})
        locked_env = policy.parent / '.env'
        locked_env.write_text('REQUESTY_API_KEY=fixture-managed\n', encoding='utf-8')
        assert client.put('/api/env', json={'key': 'REQUESTY_API_KEY', 'value': KEY,
                                            'profile': 'orchestrator'}).is_error
        assert _rpc(ws, 'prompt.submit', submit)['error']['message'] == 'permission_denied'
        assert not calls
        locked_env.unlink()
        assert _rpc(ws, 'prompt.submit', {**submit, 'profile': 'other'})['error']['message'] == 'permission_denied'
        invalid = [{**submit, 'text': 'synthetic forbidden input'},
                   {k: v for k, v in submit.items() if k != 'submission_id'},
                   {k: v for k, v in submit.items() if k != 'model_override'},
                   {'session_id': sid, 'submission_id': 'ordinary-no-text'},
                   {'session_id': sid, 'submission_id': 'ordinary-null-text', 'text': None},
                   *[{**submit, 'submission_id': bad} for bad in ('', 'x' * 129, 'x.y', 'x\n', 'é')]]
        for params in invalid:
            assert _rpc(ws, 'prompt.submit', params)['error']['message'] == 'invalid_params'
        submit['submission_id'] = 'x' * 128
        admitted = _rpc(ws, 'prompt.submit', {**submit, 'profile': None}, events)['result']['admission_id']

        if barrier_case:
            try:
                if outcome == 'reserve-first':
                    assert reserve_entered.wait(timeout=10)
                    acquired = provider_policy_lock.acquire(blocking=False)
                    if acquired:
                        provider_policy_lock.release()
                    assert not acquired, 'pause must not slip between grant read and reservation commit'
                    commit_reservation.set()
                assert reached.wait(timeout=10)
                control = {'session_id': sid, 'case_id': config['provider_verification']['case_id'], 'action': 'pause'}
                paused = _rpc(ws, 'session.provider_verification.control', control, events)['result']
                assert paused['paused'] is True
                assert paused['phase'] == ('reserved_outstanding' if outcome == 'reserve-first' else 'bound_unsent')
                assert reservations == ([admitted] if outcome == 'reserve-first' else [])
                pending = _rpc(ws, 'prompt.receipt', {'session_id': sid, 'admission_id': admitted}, events)['result']
                assert pending['status'] == 'started'
            finally:
                commit_reservation.set()
                resume.set()
        if settlement_loss:
            assert unknown.wait(timeout=15)
            monkeypatch.setattr(session_results, 'finish_result', finish)
            uncertain = _rpc(ws, 'prompt.receipt', {'session_id': sid, 'admission_id': admitted}, events)['result']
            assert uncertain['status'] == 'unknown'
            resolution = {'session_id': sid, 'admission_id': admitted,
                          'execution_generation': uncertain['execution_generation']}
            for _ in range(2):
                assert _rpc(ws, 'prompt.resolve_unknown', resolution, events)['result']['outcome'] == 'completed'
        _wait_for_completion(ws, events)
        if barrier_case:
            with provider_policy_lock:
                policy.write_text(json.dumps(config), encoding='utf-8')
        expected = {'pause-first': 'paused_not_sent', 'reserve-first': 'verified'}.get(outcome, outcome)
        if bad_envelope:
            expected = 'unattributed'
        replay = _rpc(ws, 'prompt.submit', {**submit, 'profile': 'orchestrator'}, events)['result']
        assert replay['admission_id'] == admitted
        assert _rpc(ws, 'prompt.submit', {**submit, 'submission_id': 'distinct-id'}, events)[
            'error']['message'] == ('provider_verification_paused' if barrier_case else 'admission_conflict')
        info = _rpc(ws, 'prompt.receipt', {'session_id': sid, 'admission_id': admitted, 'include_result': True})['result']
        assert info['status'] == 'terminal'
        read = info['result']['verification']
        assert read == {'session_id': sid, 'submission_id': submit['submission_id'], 'trace': sid,
                        'http_status': status, 'request_id': 'offline-upstream' if status == 200 else (
                            'offline-error' if status else None),
                        'completion_id': 'offline-completion' if status == 200 and not bad_envelope else None,
                        'served_model': served, 'nonce_match': status == 200 and not bad_envelope,
                        'cost_present': cost_present, 'cost_usd': cost, 'outcome': expected}
    with _connect(client) as ws:
        reopened = _rpc(ws, 'session.resume', {'session_id': sid})['result']
        assert _rpc(ws, 'prompt.submit', submit)['result']['admission_id'] == admitted
    assert unexpected == []
    if expected in {'not_sent', 'paused_not_sent'}:
        assert not calls
        assert not reservations
        return
    assert len(calls) == 1
    wire = calls[0]
    nonce = wire['messages'][0]['content'].split()[-1]
    assert re.fullmatch(r'verify-[0-9a-f]{16}', nonce)
    prompt = f'Reply with exactly this string and nothing else: {nonce}'
    assert wire == {'model': MODEL, 'messages': [{'role': 'user', 'content': prompt}], 'max_tokens': 64,
                    'stream': False, 'requesty': {'trace_id': sid}}
    if bad_envelope:
        assert all(message.get('content') != nonce for message in reopened['messages'])
    if expected == 'verified':
        assert [(message['role'], message['content']) for message in reopened['messages']] == [
            ('user', prompt), ('assistant', nonce)]
        assert any(_event_type(frame) == 'message.start' for frame in events)
        assert any(_event_type(frame) == 'message.complete' and frame['params']['payload']['text'] == nonce
                   for frame in events)


def test_signed_in_pause_before_binding_is_durable_and_status_is_read_only(signed_in):
    from gateway.session_identity import authenticated_subject

    client, policy, home = signed_in
    method = 'session.provider_verification.control'
    case_id = 'fixture/before-binding'
    with _connect(client) as ws:
        created = _rpc(ws, 'session.create', {'source': 'gui', 'request_id': 'pause-create',
                                              'cwd': str(home), 'ignore_rules': True})['result']
        sid = created['session_id']
        assert 'provider_verification_case' not in created
        params = {'case_id': case_id, 'session_id': sid, 'action': 'status'}
        assert _rpc(ws, method, params)['error']['message'] == 'permission_denied'
        grant = {'case_id': case_id, 'profile': 'orchestrator', 'session_id': sid,
                 'subject': authenticated_subject({'provider': 'basic', 'user_id': USER}),
                 'provider': 'requesty', 'model': MODEL, 'gateway_instance_id': 'a' * 32}
        config = {'strict_chat_bases': {'requesty': BASE}, 'provider_verification': grant}
        policy.write_text(json.dumps(config), encoding='utf-8')
        assert _rpc(ws, 'session.resume', {'session_id': sid})['result']['provider_verification_case'] == case_id
        assert _rpc(ws, method, {**params, 'profile': 'orchestrator'})['error']['message'] == 'invalid_params'
        unbound = {'case_id': case_id, 'session_id': sid, 'paused': False, 'phase': 'unbound'}
        assert _rpc(ws, method, params)['result'] == unbound
        # A status for the first grant must not create a durable case record.
        grant['subject'] = 'wrong-synthetic-subject'
        policy.write_text(json.dumps(config), encoding='utf-8')
        assert _rpc(ws, method, params)['error']['message'] == 'permission_denied'
        grant['subject'] = authenticated_subject({'provider': 'basic', 'user_id': USER})
        policy.write_text(json.dumps(config), encoding='utf-8')
        assert _rpc(ws, method, {**params, 'action': 'pause'})['result'] == {**unbound, 'paused': True}
    with _connect(client) as ws:
        _rpc(ws, 'session.resume', {'session_id': sid})
        assert _rpc(ws, method, params)['result'] == {**unbound, 'paused': True}
        assert _rpc(ws, method, {**params, 'action': 'pause'})['result'] == {**unbound, 'paused': True}
        submit = {'session_id': sid, 'submission_id': 'no-bind', 'purpose': 'provider_verification',
                  'model_override': {'provider': 'requesty', 'model': MODEL}}
        assert _rpc(ws, 'prompt.submit', submit)['error']['message'] == 'provider_verification_paused'
        grant['gateway_instance_id'] = 'b' * 32
        policy.write_text(json.dumps(config), encoding='utf-8')
        assert _rpc(ws, method, params)['error']['message'] == 'gateway_changed'
        assert _rpc(ws, 'prompt.submit', submit)['error']['message'] == 'gateway_changed'
