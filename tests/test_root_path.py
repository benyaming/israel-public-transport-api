import importlib

import pytest
from starlette.testclient import TestClient

from israel_transport_api.config import env


@pytest.mark.parametrize('value', ['il_transport', '/il_transport', 'il_transport/', '/il_transport/'])
def test_app_root_path_is_normalized(monkeypatch, value):
    from israel_transport_api import main
    monkeypatch.setattr(env, 'ROOT_PATH', value)
    try:
        reloaded = importlib.reload(main)
        assert reloaded.app.root_path == '/il_transport'
        schema = TestClient(reloaded.app).get('/openapi.json', headers={'X-Forwarded-Prefix': ''}).json()
        assert schema['servers'] == [{'url': '/il_transport'}]
        assert 'BearerAuth' in schema['components']['securitySchemes']
    finally:
        monkeypatch.undo()
        importlib.reload(main)


def test_default_root_path_has_no_double_slash(monkeypatch):
    from israel_transport_api import main
    monkeypatch.setattr(env, 'ROOT_PATH', '/')
    try:
        assert importlib.reload(main).app.root_path == ''
    finally:
        monkeypatch.undo()
        importlib.reload(main)
