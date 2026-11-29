"""The Settings key catalog and credential writer use the same profile in a warm process."""
import json
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_cli.web_routers.config_env import router


def test_provider_catalog_and_save_stay_in_requested_profile(tmp_path, monkeypatch):
    root = tmp_path / '.hermes'
    selected = root / 'profiles' / 'orchestrator'
    sibling = root / 'profiles' / 'sibling'
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setenv('HERMES_HOME', str(root))
    model = {'provider': 'openai-codex', 'default': 'gpt-6.2-sol'}
    for home in (root, selected, sibling):
        home.mkdir(parents=True, exist_ok=True)
        (home / 'config.yaml').write_text(json.dumps({
            'model': model, 'fallback_providers': [],
            'plugins': {'enabled': ['key-fixture'] if home == selected else []},
        }), encoding='utf-8')
        (home / '.env').write_text('', encoding='utf-8')
    plugin = selected / 'plugins' / 'key-fixture'
    plugin.mkdir(parents=True)
    (plugin / 'plugin.yaml').write_text('name: key-fixture\nkind: model-provider\nversion: 0.1.0\n', encoding='utf-8')
    (plugin / '__init__.py').write_text(
        'from providers import register_provider\n'
        'from providers.base import ProviderProfile\n'
        'register_provider(ProviderProfile(name="key-fixture", auth_type="api_key", '
        'env_vars=("KEY_FIXTURE_API_KEY",), base_url="https://fixture.test/v1"))\n',
        encoding='utf-8',
    )
    key = 'KEY_FIXTURE_API_KEY'
    dummy = 'synthetic-requesty-like-key-not-a-credential'
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        def rows(profile=None):
            response = client.get('/api/env', params={'profile': profile} if profile else None)
            response.raise_for_status()
            return response.json()

        assert key not in rows()
        row = rows('orchestrator')[key]
        assert (row['category'], row['provider']) == ('provider', 'key-fixture')
        assert row['provider_primary'] and row['is_password'] and not row['is_set']
        assert key not in rows('sibling')
        saved = client.put('/api/env', json={'key': key, 'value': dummy, 'profile': 'orchestrator'})
        saved.raise_for_status()
        row = rows('orchestrator')[key]
        assert row['is_set'] and dummy not in row['redacted_value']
        assert key not in rows() and key not in rows('sibling')

    assert dummy in (selected / '.env').read_text(encoding='utf-8')
    assert all((home / '.env').read_text(encoding='utf-8') == '' for home in (root, sibling))
    cfg = json.loads((selected / 'config.yaml').read_text(encoding='utf-8'))
    assert cfg['model'] == model and cfg['fallback_providers'] == []
