"""The managed provider cannot fall through to an ambient SDK transport."""
import json
from types import SimpleNamespace

import httpx
import pytest

from agent import process_bootstrap, strict_chat_transport
from agent.agent_runtime_helpers import create_openai_client
from agent.model_metadata import fetch_endpoint_model_metadata
from agent.strict_chat_transport import StrictChatTransportError

BASE = 'https://router.requesty.ai/v1'
KEY = 'synthetic-no-real-credential'


@pytest.fixture
def managed(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_MANAGED_DIR', str(tmp_path))
    (tmp_path / 'provider-policy.yaml').write_text(json.dumps({'strict_chat_bases': {'requesty': BASE}}), encoding='utf-8')


def test_normal_chat_rebuild_fails_closed_only_for_pinned_route(managed, monkeypatch):
    constructed = []
    monkeypatch.setattr(process_bootstrap, 'OpenAI', lambda **kw: constructed.append(kw) or object())

    def no_http(*args, **kwargs):
        raise RuntimeError('synthetic transport construction failure')

    monkeypatch.setattr(strict_chat_transport, 'strict_http_client', no_http)
    agent = SimpleNamespace(provider='requesty', _build_keepalive_http_client=lambda *a, **kw: None,
                            _client_log_context=lambda: '')
    with pytest.raises(StrictChatTransportError, match='Unable to construct'):
        create_openai_client(agent, {'base_url': BASE, 'api_key': KEY}, reason='rebuild', shared=False)
    assert not constructed
    agent.provider = 'unrelated-fixture'
    create_openai_client(agent, {'base_url': BASE, 'api_key': KEY}, reason='rebuild', shared=False)
    assert len(constructed) == 1 and 'http_client' not in constructed[0]


@pytest.mark.parametrize('override', [
    'http://router.requesty.ai/v1', 'https://router.requesty.ai:444/v1',
    'https://sub.router.requesty.ai/v1', 'https://router.requesty.ai.evil.invalid/v1',
    'https://who:what@router.requesty.ai/v1', BASE + '?forward=1', BASE + '/alternative',
])
def test_normal_chat_rejects_route_override_before_sdk_construction(managed, monkeypatch, override):
    def forbidden(**kw):
        pytest.fail('outside policy: SDK constructed')

    monkeypatch.setattr(process_bootstrap, 'OpenAI', forbidden)
    with pytest.raises(StrictChatTransportError, match='differs'):
        create_openai_client(SimpleNamespace(provider='requesty'), {'base_url': override, 'api_key': KEY},
                             reason='rebuild', shared=False)


def test_credentialed_metadata_does_not_follow_a_redirect(managed, monkeypatch):
    observed = []
    construct = httpx.Client.__init__

    def respond(request):
        observed.append((request.method, str(request.url), request.headers.get('Authorization')))
        return httpx.Response(307, headers={'Location': 'https://unrelated.invalid/v1/models'})

    def offline(self, *args, **kwargs):
        assert kwargs['verify'] is True and kwargs['trust_env'] is False
        kwargs['transport'] = httpx.MockTransport(respond)
        construct(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, '__init__', offline)
    assert fetch_endpoint_model_metadata(BASE, KEY, force_refresh=True) == {}
    assert observed == [('GET', BASE + '/models', f'Bearer {KEY}')]


@pytest.mark.parametrize('invalid', ['strict_chat_bases: [', 'strict_chat_bases: []',
                                    'strict_chat_bases: {requesty: http://wrong.test/v1}', None])
def test_invalid_policy_retains_pins_without_reviving_grant(managed, tmp_path, monkeypatch, invalid):
    from pathlib import Path
    from hermes_cli.managed_scope import load_managed_provider_policy

    policy = tmp_path / 'provider-policy.yaml'
    valid = {'strict_chat_bases': {'requesty': BASE}, 'provider_verification': {'case_id': 'test'}}
    policy.write_text(json.dumps(valid), encoding='utf-8')
    assert load_managed_provider_policy() == valid
    if invalid is None:
        read_text = Path.read_text

        def deny(path, *args, **kwargs):
            if path == policy:
                raise PermissionError('synthetic unreadable policy')
            return read_text(path, *args, **kwargs)

        policy.write_text(json.dumps(valid) + '\n', encoding='utf-8')
        with monkeypatch.context() as patch:
            patch.setattr(Path, 'read_text', deny)
            assert load_managed_provider_policy() == {'strict_chat_bases': {'requesty': BASE}}
    else:
        policy.write_text(invalid, encoding='utf-8')
        assert load_managed_provider_policy() == {'strict_chat_bases': {'requesty': BASE}}
    assert strict_chat_transport.strict_chat_base('unrelated-fixture') is None
    policy.write_text('{"strict_chat_bases": {}}', encoding='utf-8')
    assert strict_chat_transport.strict_chat_base('requesty') is None
