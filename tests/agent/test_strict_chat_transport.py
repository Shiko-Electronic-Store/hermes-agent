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


def test_normal_requesty_preserves_sdk_timeouts_without_changing_one_shot():
    agent = SimpleNamespace(provider='requesty')
    ordinary_default = httpx.Timeout(connect=15, read=None, write=15, pool=10)
    for options, expected in (({}, ordinary_default), ({'timeout': 41.0}, 41.0), ({'timeout': None}, None)):
        with create_openai_client(agent, {'base_url': BASE, 'api_key': KEY, **options},
                                  reason='initial', shared=False) as client:
            assert client.timeout == expected and client.max_retries == 0
    with strict_chat_transport.strict_openai_client(BASE, api_key=KEY, raw_response=True) as one_shot:
        assert one_shot.timeout == 20.0 and one_shot.max_retries == 0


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
    policy.write_text('{}', encoding='utf-8')
    assert load_managed_provider_policy() == {'strict_chat_bases': {}}
    policy.write_text('strict_chat_bases: [', encoding='utf-8')
    assert load_managed_provider_policy() == {'strict_chat_bases': {}}
    with pytest.raises(StrictChatTransportError):
        strict_chat_transport.strict_chat_base('requesty')


def test_unmanaged_direct_requesty_uses_strict_client(monkeypatch):
    monkeypatch.delenv('HERMES_MANAGED_DIR', raising=False)
    calls = []
    monkeypatch.setattr(process_bootstrap, 'OpenAI', lambda **kwargs: pytest.fail('generic client'))
    monkeypatch.setattr(strict_chat_transport, 'strict_openai_client',
                        lambda base, **kwargs: calls.append((base, kwargs['api_key'])) or object())
    agent = SimpleNamespace(provider='requesty')
    create_openai_client(agent, {'base_url': BASE, 'api_key': KEY}, reason='initial', shared=False)
    with pytest.raises(StrictChatTransportError):
        create_openai_client(agent, {'base_url': 'https://foreign.invalid/v1', 'api_key': KEY},
                             reason='initial', shared=False)
    assert calls == [(BASE, KEY)]


@pytest.mark.parametrize('policy', [None, 'strict_chat_bases: [', '{}',
                                    'strict_chat_bases: {requesty: https://invalid.test/v1}'])
def test_cold_policy_never_builds_generic_requesty_client(tmp_path, monkeypatch, policy):
    monkeypatch.setenv('HERMES_MANAGED_DIR', str(tmp_path))
    if policy is not None:
        (tmp_path / 'provider-policy.yaml').write_text(policy, encoding='utf-8')
    built = []
    monkeypatch.setattr(process_bootstrap, 'OpenAI', lambda **kwargs: built.append(kwargs))
    agent = SimpleNamespace(provider='requesty', _client_log_context=lambda: '',
                            _build_keepalive_http_client=lambda *args, **kwargs: None)
    with pytest.raises(StrictChatTransportError, match='administrator-managed'):
        create_openai_client(agent, {'base_url': BASE, 'api_key': KEY}, reason='initial', shared=False)
    assert built == []
    agent.provider = 'ordinary-fixture'
    create_openai_client(agent, {'base_url': 'https://ordinary.invalid/v1', 'api_key': KEY},
                         reason='initial', shared=False)
    assert len(built) == 1


@pytest.mark.parametrize('base,relay', [(BASE, ''), ('https://foreign.invalid/v1', ''),
                                       (BASE, 'https://foreign.invalid/v1')])
def test_picker_binds_provider_before_exposing_catalog_credential(managed, monkeypatch, base, relay):
    from hermes_cli import models
    import providers
    from providers.base import ProviderProfile

    class FixtureProvider(ProviderProfile):
        def fetch_models(self, **kwargs):
            pytest.fail('credential was handed to provider catalog hook')

    profile = FixtureProvider(name='requesty', auth_type='api_key', base_url=BASE,
                              fallback_models=('fixture/curated',))
    monkeypatch.setattr(providers, 'get_provider_profile', lambda name: profile)
    monkeypatch.setattr(models, 'normalize_provider', lambda name: name)
    monkeypatch.setattr(models, '_get_model_config_dict', lambda: {'provider': 'requesty', 'base_url': relay})
    monkeypatch.setattr(models, '_api_key_credentials', lambda name: (KEY, base))
    construct = httpx.Client.__init__
    observed = []

    def respond(request):
        observed.append((str(request.url), request.headers.get('Authorization')))
        return httpx.Response(200, json={'data': [{'id': 'fixture/live'}]})

    def offline(self, *args, **kwargs):
        kwargs['transport'] = httpx.MockTransport(respond)
        construct(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, '__init__', offline)
    rows = models.provider_model_ids('requesty')
    allowed = base == BASE and not relay
    assert observed == ([(BASE + '/models', f'Bearer {KEY}')] if allowed else [])
    assert ('fixture/live' in rows) == allowed
