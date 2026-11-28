"""Signed-in Webapp → profile ticket → native session FIFO → isolated provider peer."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import socket
import ssl
from threading import Thread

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
              'fallback_providers': [], 'plugins': {'enabled': ['requesty']},
              'auxiliary': {'title_generation': {'enabled': False}},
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
        authority = SessionAuthority(runner, profile_id=str(home), instance_id='fixture', persistence=store,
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


def _tls_peer(tmp_path, monkeypatch, cleanup, peer):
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
        return resolve(name, port, *args, **kwargs)

    monkeypatch.setattr(socket, 'getaddrinfo', loopback)
    monkeypatch.setattr(certifi, 'where', lambda: str(ca))


@pytest.mark.parametrize('outcome,status,served,cost_present,cost', [
    ('verified', 200, MODEL, True, 0),
    ('unattributed', 200, MODEL, False, None),
    ('unattributed', 200, 'vendor/substituted', True, 0),
    ('upstream_error', 503, None, False, None),
    ('upstream_error', 307, None, False, None),
    ('ambiguous', None, None, False, None),
    ('not_sent', None, None, False, None),
])
def test_signed_in_native_receipt_never_reposts(signed_in, monkeypatch, tmp_path, request,
                                              outcome, status, served, cost_present, cost):
    from gateway.session_identity import authenticated_subject

    client, policy, home = signed_in
    calls, events = [], []
    orig = httpx.Client.__init__

    def peer(req):
        assert req.url.host == 'router.requesty.ai' and req.url.scheme == 'https' and req.url.port in (None, 443)
        if req.method == 'GET':
            assert req.url.path == '/v1/models' and 'Authorization' not in req.headers and req.content == b''
            return httpx.Response(200, json={'data': [{'id': MODEL}]})
        assert req.url.path == '/v1/chat/completions'
        assert req.headers.get('Authorization') == f'Bearer {KEY}' and 'X-Foreign' not in req.headers
        body = json.loads(req.content)
        calls.append(body)
        if status is None:
            raise httpx.ReadTimeout('synthetic loss after send', request=req)
        if status != 200:
            return httpx.Response(status, headers={'Location': 'https://foreign.invalid/v1/chat/completions',
                                                  'x-request-id': 'offline-error'}, json={'error': 'synthetic'})
        reply = body['messages'][0]['content'].split()[-1]
        return httpx.Response(200, headers={'x-request-id': 'offline-upstream'}, json={
            'id': 'offline-completion', 'model': served,
            'choices': [{'message': {'role': 'assistant', 'content': reply}, 'finish_reason': 'stop'}],
            'usage': {'cost': cost} if cost_present else {},
        })

    def route_peer(self, *args, **kwargs):
        if kwargs.get('event_hooks', {}).get('request') and kwargs.get('trust_env') is False:
            kwargs['transport'] = httpx.MockTransport(peer)
        orig(self, *args, **kwargs)

    if outcome == 'verified':
        _tls_peer(tmp_path, monkeypatch, request.addfinalizer, peer)
    else:
        monkeypatch.setattr(httpx.Client, '__init__', route_peer)
    if outcome == 'not_sent':
        from persistence.core.errors import AuthorityRefusal
        from persistence.sqlite.authority.admissions import SQLiteAdmissionRepository

        def refuse_reservation(self, **kwargs):
            raise AuthorityRefusal('admission_conflict')

        monkeypatch.setattr(SQLiteAdmissionRepository, 'reserve_provider_verification', refuse_reservation)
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
            'provider': 'requesty', 'model': MODEL,
        }}
        # The same data in writable profile Settings is not a deployment grant.
        settings = home / 'config.yaml'
        saved = settings.read_text(encoding='utf-8')
        settings.write_text(json.dumps(json.loads(saved) | config), encoding='utf-8')
        assert _rpc(ws, 'prompt.submit', submit)['error']['data']['reason'] == 'permission_denied'
        settings.write_text(saved, encoding='utf-8')
        policy.write_text(json.dumps(config), encoding='utf-8')
        assert 'error' in _rpc(ws, 'prompt.submit', {**submit, 'text': 'must not leave the machine'})
        admitted = _rpc(ws, 'prompt.submit', submit, events)['result']['admission_id']
        assert 'error' in _rpc(ws, 'prompt.submit', {**submit, 'submission_id': 'distinct-id'}, events)
        _wait_for_completion(ws, events)
        info = _rpc(ws, 'prompt.receipt', {'session_id': sid, 'admission_id': admitted, 'include_result': True})['result']
        assert info['status'] == 'terminal'
        read = info['result']['verification']
        assert read == {'session_id': sid, 'submission_id': submit['submission_id'], 'trace': sid,
                        'http_status': status, 'request_id': 'offline-upstream' if status == 200 else (
                            'offline-error' if status else None),
                        'completion_id': 'offline-completion' if status == 200 else None,
                        'served_model': served, 'nonce_match': status == 200, 'cost_present': cost_present,
                        'cost_usd': cost, 'outcome': outcome}
    with _connect(client) as ws:
        reopened = _rpc(ws, 'session.resume', {'session_id': sid})['result']
        assert _rpc(ws, 'prompt.submit', submit)['result']['admission_id'] == admitted
    if outcome == 'not_sent':
        assert not calls
        return
    assert len(calls) == 1
    wire = calls[0]
    prompt = wire['messages'][0]['content']
    nonce = prompt.split()[-1]
    assert re.fullmatch(r'verify-[0-9a-f]{16}', nonce)
    assert wire == {'model': MODEL, 'messages': [{'role': 'user', 'content': prompt}], 'max_tokens': 64,
                    'stream': False, 'requesty': {'trace_id': sid}}
    if outcome == 'verified':
        assert any(message['role'] == 'assistant' and message['content'] == nonce for message in reopened['messages'])
        assert any(message['role'] == 'user' and message['content'] == prompt for message in reopened['messages'])
        assert any(_event_type(frame) == 'message.start' for frame in events)
        assert any(_event_type(frame) == 'message.complete' and frame['params']['payload']['text'] == nonce
                   for frame in events)
