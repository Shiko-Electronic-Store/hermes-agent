"""Signed-in Webapp → profile ticket → native session FIFO → isolated provider peer."""
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import socket
import sqlite3
import ssl
from threading import Event, Thread
import time
from types import SimpleNamespace

import anyio
import httpx
import pytest

from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle
from tests.hermes_cli.test_webapp_gated_sign_out import WEBAPP, USER, _sign_in_with_password, gated, sign_out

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
    ('unsafe-id', 200, MODEL, True, 0, False),
    ('generic-id-only', 200, MODEL, True, 0, False),
    ('cleanup-error', 200, MODEL, True, 0, False),
    ('captured-unattributed-echo', 200, MODEL, False, None, True),
    ('captured-verified-mismatch', 200, MODEL, True, 0, True),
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
    vendor_id = 'req_Synthetic123'
    sensitive_shape = 'sk-synthetic/credential:do-not-persist'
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
                                                  'x-request-id': sensitive_shape,
                                                  'x-requesty-request-id': vendor_id},
                                  json={'error': {'message': sensitive_shape}, 'id': sensitive_shape, 'model': MODEL})
        reply = body['messages'][0]['content'].split()[-1]
        headers = {'x-request-id': sensitive_shape}
        if outcome != 'generic-id-only':
            headers['x-requesty-request-id'] = f'req_{sensitive_shape}' if outcome == 'unsafe-id' else vendor_id
        return httpx.Response(200, headers=headers, json={
            'id': sensitive_shape, 'model': sensitive_shape if served not in {None, MODEL} else MODEL,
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
    if outcome == 'cleanup-error':
        from gateway import session_provider_verification as verification
        client_factory = verification.strict_openai_client

        @contextmanager
        def fail_on_exit(*args, **kwargs):
            with client_factory(*args, **kwargs) as peer_client:
                yield peer_client
            raise OSError('synthetic client cleanup failure')

        monkeypatch.setattr(verification, 'strict_openai_client', fail_on_exit)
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
            if outcome.startswith('captured-'):
                raw = kwargs['result']['result']
                raw.update(final_response=(calls[0]['messages'][0]['content'].split()[-1]
                                           if outcome == 'captured-unattributed-echo' else 'wrong-captured-text'),
                           local_viewer=True, response_transformed=True, warning='fixture-discarded-warning')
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
                    assert acquired, 'reservation must not block unrelated provider policy reads'
                    commit_reservation.set()
                assert reached.wait(timeout=10)
                control = {'session_id': sid, 'case_id': config['provider_verification']['case_id'], 'action': 'pause'}
                if outcome == 'pause-first':
                    # The attached, already-bound case can still be fenced with the same
                    # grant and Settings authority after the transport pin disappears.
                    policy.write_text(json.dumps({'provider_verification': config['provider_verification']}))
                    with _connect(client) as reconnected:
                        snapshot = _rpc(reconnected, 'session.resume', {'session_id': sid})['result']
                        assert snapshot['provider_verification_case'] == control['case_id']
                        assert _rpc(reconnected, 'session.provider_verification.control',
                                    {**control, 'action': 'status'})['result']['phase'] == 'bound_unsent'
                paused = _rpc(ws, 'session.provider_verification.control', control, events)['result']
                assert paused['paused'] is True
                assert paused['phase'] == ('reserved_outstanding' if outcome == 'reserve-first' else 'bound_unsent')
                assert reservations == ([admitted] if outcome == 'reserve-first' else [])
                pending = _rpc(ws, 'prompt.receipt', {'session_id': sid, 'admission_id': admitted}, events)['result']
                assert pending['status'] == 'started'
                if outcome == 'pause-first':
                    policy.write_text(json.dumps(config))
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
                assert _rpc(ws, 'prompt.resolve_unknown', resolution, events)['result']['outcome'] == (
                    'failed' if outcome.startswith('captured-') else 'completed')
        _wait_for_completion(ws, events)
        if barrier_case:
            with provider_policy_lock:
                policy.write_text(json.dumps(config), encoding='utf-8')
        expected = {'pause-first': 'paused_not_sent', 'reserve-first': 'verified',
                    'unsafe-id': 'unattributed', 'generic-id-only': 'unattributed',
                    'cleanup-error': 'unattributed', 'captured-unattributed-echo': 'unattributed',
                    'captured-verified-mismatch': 'unattributed'}.get(outcome, outcome)
        if bad_envelope:
            expected = 'unattributed'
        replay = _rpc(ws, 'prompt.submit', {**submit, 'profile': 'orchestrator'}, events)['result']
        assert replay['admission_id'] == admitted
        assert _rpc(ws, 'prompt.submit', {**submit, 'submission_id': 'distinct-id'}, events)[
            'error']['message'] == ('provider_verification_paused' if barrier_case else 'admission_conflict')
        info = _rpc(ws, 'prompt.receipt', {'session_id': sid, 'admission_id': admitted, 'include_result': True})['result']
        assert info['status'] == 'terminal'
        if outcome == 'cleanup-error':
            assert info['outcome'] == 'failed'
        read = info['result']['verification']
        assert read == {'session_id': sid, 'submission_id': submit['submission_id'], 'trace': sid,
                        'http_status': status, 'request_id': vendor_id if status == 200 and served == MODEL
                        and outcome not in {'unsafe-id', 'generic-id-only'} else None,
                        'completion_id': None,
                        'served_model': MODEL if served == MODEL else None,
                        'nonce_match': status == 200 and not bad_envelope and outcome != 'captured-verified-mismatch',
                        'cost_present': cost_present, 'cost_usd': cost, 'outcome': expected}
        warm = _rpc(ws, 'session.resume', {'session_id': sid}, events)['result']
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
    if expected == 'unattributed':
        for view in (warm, reopened):
            assert [(m['role'], m['content'], m.get('display_kind')) for m in view['messages']] == [
                ('user', prompt, None),
                ('assistant', 'Provider verification did not return a verified reply.', 'failed_turn'),
            ]
        assert all(frame['params']['payload'].get('text') != nonce for frame in events
                   if _event_type(frame) == 'message.complete')
        if outcome.startswith('captured-'):
            frames = [frame['params']['payload'] for frame in events if _event_type(frame) == 'message.complete']
            assert frames and all(frame.get('text') == '' and frame.get('outcome') == 'failed'
                                  and 'warning' not in frame for frame in frames)
        assert not info['result'].get('final_response')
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
        for field, value in [('profile', 'other'), ('provider', 'openrouter'), ('model', 'synthetic/other')]:
            invalid = {**grant, field: value}
            policy.write_text(json.dumps({**config, 'provider_verification': invalid}), encoding='utf-8')
            resumed = _rpc(ws, 'session.resume', {'session_id': sid})['result']
            assert 'provider_verification_case' not in resumed
            assert _rpc(ws, method, params)['error']['message'] == 'permission_denied'
            assert _rpc(ws, 'prompt.submit', {'session_id': sid, 'submission_id': 'out-of-scope',
                        'purpose': 'provider_verification', 'model_override': {
                            'provider': invalid['provider'], 'model': invalid['model'],
                        }})['error']['message'] == 'permission_denied'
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


@pytest.mark.parametrize('revocation', ['missing-pin', 'wrong-pin', 'queued-pin', 'queued-grant', 'queued-settings'])
def test_verification_binding_requires_current_policy_and_settings(signed_in, monkeypatch, revocation):
    from gateway.session_identity import authenticated_subject
    from persistence.sqlite.authority import _admission_store
    from tests.fixtures.storage_holder import raw_holder

    client, policy, home = signed_in
    blocked, released = Event(), Event()
    with _connect(client) as ws:
        sid = _rpc(ws, 'session.create', {'source': 'gui', 'request_id': 'binding-case',
                                         'cwd': str(home), 'ignore_rules': True})['result']['session_id']
        grant = {'case_id': 'fixture/binding-case', 'profile': 'orchestrator', 'session_id': sid,
                 'subject': authenticated_subject({'provider': 'basic', 'user_id': USER}),
                 'provider': 'requesty', 'model': MODEL, 'gateway_instance_id': 'a' * 32}
        allowed = {'strict_chat_bases': {'requesty': BASE}, 'provider_verification': grant}
        missing = {'provider_verification': grant}
        wrong = {**allowed, 'strict_chat_bases': {'requesty': 'https://foreign.invalid/v1'}}
        submit = {'session_id': sid, 'submission_id': 'binding-attempt', 'purpose': 'provider_verification',
                  'model_override': {'provider': 'requesty', 'model': MODEL}}
        if not revocation.startswith('queued'):
            policy.write_text(json.dumps(missing if revocation == 'missing-pin' else wrong))
            view = _rpc(ws, 'session.resume', {'session_id': sid})['result']
            assert 'provider_verification_case' not in view
            control = {'session_id': sid, 'case_id': grant['case_id'], 'action': 'pause'}
            assert _rpc(ws, 'session.provider_verification.control', control)['error']['message'] == 'permission_denied'
            response = _rpc(ws, 'prompt.submit', submit)
        else:
            policy.write_text(json.dumps(allowed))
            _rpc(ws, 'session.resume', {'session_id': sid})
            raise_gate = _admission_store.raise_gate

            def binding_gate(gate):
                blocked.set()
                assert released.wait(8)
                return raise_gate(gate)

            monkeypatch.setattr(_admission_store, 'raise_gate', binding_gate)

            def revoke():
                try:
                    assert blocked.wait(8)
                    if revocation == 'queued-settings':
                        (policy.parent / '.env').write_text('REQUESTY_API_KEY=fixture-locked\n')
                    else:
                        replacement = policy.with_suffix('.replacement')
                        replacement.write_text(json.dumps(missing if revocation == 'queued-pin' else {
                            **allowed, 'provider_verification': {**grant, 'case_id': 'fixture/changed-case'},
                        }))
                        replacement.replace(policy)
                finally:
                    released.set()

            writer = Thread(target=revoke)
            writer.start()
            try:
                response = _rpc(ws, 'prompt.submit', submit)
            finally:
                released.set()
                writer.join(9)
            assert blocked.is_set() and not writer.is_alive()
        assert response['error']['message'] == 'permission_denied'
        store = storage_handle(home)
        assert not store.admissions.list(session_id=sid, pending_only=False)
        with raw_holder(store)._read_ctx() as conn:
            assert conn.execute('SELECT 1 FROM state_meta WHERE key GLOB ?',
                                ('gateway.provider_verification.*',)).fetchone() is None


@pytest.mark.parametrize(('phase', 'change'), [
    ('admit', 'pin'), ('reserve', 'pin'), ('reserve', 'grant'), ('reserve', 'settings'), ('reserve', 'estop'),
    ('admit', 'sign-out'), ('reserve', 'sign-out'), ('bound-pause', 'sign-out'),
    ('unbound-pause', 'pin'), ('unbound-pause', 'grant'), ('unbound-pause', 'settings'),
    ('bound-pause', 'pin'), ('bound-pause', 'grant'), ('bound-pause', 'settings'),
])
def test_current_authority_after_independent_sqlite_writer_wait(signed_in, monkeypatch, request, phase, change):
    from agent import models_dev
    from agent.strict_chat_transport import strict_chat_base
    from gateway import session_provider_verification as verification
    from gateway.session_identity import authenticated_subject
    from hermes_constants import profile_name_for_home, reset_hermes_home_override, set_hermes_home_override
    from persistence.sqlite.authority import _admission_store as ledger

    client, policy, home = signed_in
    sign_out = request.getfixturevalue('sign_out') if change == 'sign-out' else None
    entered, worker_blocked, run_worker, locked = Event(), Event(), Event(), Event()
    writer_done = Event()
    posts = []
    monkeypatch.setattr(models_dev, '_models_dev_cache', {'fixture': {'models': {}}})
    monkeypatch.setattr(models_dev, '_models_dev_cache_time', time.time())
    client.put('/api/env', json={'key': 'REQUESTY_API_KEY', 'value': KEY, 'profile': 'orchestrator'}).raise_for_status()

    def model_catalog(_base):
        worker_blocked.set()
        assert run_worker.wait(10)
        return [{'id': MODEL}] if phase == 'reserve' else []

    def unexpected_post(**kwargs):
        posts.append(kwargs)
        raise AssertionError('revoked verification reached the transport')

    @contextmanager
    def offline_client(*args, **kwargs):
        completions = SimpleNamespace(with_raw_response=SimpleNamespace(create=unexpected_post))
        yield SimpleNamespace(chat=SimpleNamespace(completions=completions))

    monkeypatch.setattr(verification, 'fetch_pinned_models', model_catalog)
    monkeypatch.setattr(verification, 'strict_openai_client', offline_client)
    with _connect(client) as ws:
        sid = _rpc(ws, 'session.create', {'source': 'gui', 'request_id': 'writer-wait',
                                         'cwd': str(home), 'ignore_rules': True})['result']['session_id']
        grant = {'case_id': 'fixture/writer-wait', 'profile': 'orchestrator', 'session_id': sid,
                 'subject': authenticated_subject({'provider': 'basic', 'user_id': USER}),
                 'provider': 'requesty', 'model': MODEL, 'gateway_instance_id': 'a' * 32}
        allowed = {'strict_chat_bases': {'requesty': BASE}, 'provider_verification': grant}
        policy.write_text(json.dumps(allowed))
        _rpc(ws, 'session.resume', {'session_id': sid})
        submission = {'session_id': sid, 'submission_id': 'writer-wait-input', 'purpose': 'provider_verification',
                      'model_override': {'provider': 'requesty', 'model': MODEL}}
        control = {'session_id': sid, 'case_id': grant['case_id'], 'action': 'pause'}
        bound = phase in {'reserve', 'bound-pause'}
        aid = None
        if bound:
            aid = _rpc(ws, 'prompt.submit', submission)['result']['admission_id']
            assert worker_blocked.wait(8)

        verb = {'admit': 'admit_session_input', 'reserve': 'reserve_provider_verification'}.get(
            phase, 'provider_verification_control')
        real = getattr(ledger, verb)

        def observe(holder, *args, **kwargs):
            # Observe the actual BEGIN that must contend with the other connection.
            conn = holder._conn
            assert conn is not None
            conn.set_trace_callback(lambda sql: entered.set() if sql == 'BEGIN IMMEDIATE' else None)
            try:
                return real(holder, *args, **kwargs)
            finally:
                conn.set_trace_callback(None)
                writer_done.set()

        monkeypatch.setattr(ledger, verb, observe)
        locked_env = policy.parent / '.env'
        estop = home / 'ESTOP'

        def sibling_provider_read():
            sibling = home.parent / 'other'
            token = set_hermes_home_override(sibling)
            try:
                assert profile_name_for_home(sibling) == 'other'
                return strict_chat_base('requesty')
            finally:
                reset_hermes_home_override(token)

        def contend(pool):
            with closing(sqlite3.connect(home / 'state.db', isolation_level=None)) as db:
                db.execute('BEGIN IMMEDIATE')
                try:
                    locked.set()
                    assert entered.wait(8)
                    assert pool.submit(sibling_provider_read).result(timeout=3) == BASE
                    if change == 'settings':
                        locked_env.write_text('REQUESTY_API_KEY=fixture-managed\n')
                    elif change == 'estop':
                        estop.touch()
                    elif sign_out is not None:
                        sign_out()
                    else:
                        staged = policy.with_suffix('.staged')
                        staged.write_text(json.dumps({'provider_verification': grant} if change == 'pin' else {
                            'strict_chat_bases': {'requesty': BASE},
                        }))
                        staged.replace(policy)
                finally:
                    db.rollback()

        events = []
        with ThreadPoolExecutor(max_workers=2) as pool:
            contender = pool.submit(contend, pool)
            assert locked.wait(8)
            try:
                if sign_out is not None:
                    if phase == 'reserve':
                        run_worker.set()
                    else:
                        method, params = ('prompt.submit', submission) if phase == 'admit' else (
                            'session.provider_verification.control', control)
                        ws.send_json({'id': 'sign-out-wait', 'jsonrpc': '2.0', 'method': method, 'params': params})
                    contender.result(timeout=10)
                    assert writer_done.wait(8)
                elif phase == 'reserve':
                    run_worker.set()
                    _wait_for_completion(ws, events)
                else:
                    result = (_rpc(ws, 'prompt.submit', submission) if phase == 'admit' else
                              _rpc(ws, 'session.provider_verification.control', control))
                    if phase == 'bound-pause' and change == 'pin':
                        assert result['result']['paused'] and result['result']['phase'] == 'bound_unsent'
                    else:
                        assert result['error']['message'] == 'permission_denied'
            finally:
                contender.result(timeout=10)
                run_worker.set()
        if bound and phase == 'bound-pause' and sign_out is None:
            _wait_for_completion(ws, events)
        if sign_out is not None:
            from tests.waiting import wait_until

            assert json.loads(policy.read_text()) == allowed
            assert not locked_env.exists()
            assert client.get('/api/env', params={'profile': 'orchestrator'}).status_code == 401
            _sign_in_with_password(client)
            with _connect(client) as fresh:
                resumed = _rpc(fresh, 'session.resume', {'session_id': sid})['result']
                assert resumed['provider_verification_case'] == grant['case_id']

                def current_case():
                    return _rpc(fresh, 'session.provider_verification.control', {**control, 'action': 'status'})['result']

                if bound:
                    wait_until(lambda: current_case()['phase'] == 'settled', timeout=8)
                    case = current_case()
                    assert case['outcome'] == 'not_sent' and not case['paused'] and 'trace' not in case
                    receipt = _rpc(fresh, 'prompt.receipt', {'session_id': sid, 'admission_id': aid,
                                                            'include_result': True})['result']
                    assert receipt['result']['verification']['outcome'] == 'not_sent'
                    assert _rpc(fresh, 'prompt.submit', submission)['result']['admission_id'] == aid
                else:
                    assert current_case()['phase'] == 'unbound'
                assert not posts
            return
        policy.write_text(json.dumps(allowed))
        locked_env.unlink(missing_ok=True)
        estop.unlink(missing_ok=True)
        case = _rpc(ws, 'session.provider_verification.control', {**control, 'action': 'status'})['result']
        assert case['paused'] == (phase == 'bound-pause' and change == 'pin')
        assert 'trace' not in case and not posts
        if bound:
            assert case['phase'] == 'settled' and case['outcome'] == ('paused_not_sent' if case['paused'] else 'not_sent')
            receipt = _rpc(ws, 'prompt.receipt', {'session_id': sid, 'admission_id': aid, 'include_result': True})['result']
            assert receipt['result']['verification']['outcome'] == case['outcome']
        else:
            assert case['phase'] == 'unbound'
