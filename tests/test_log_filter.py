import json
import logging
import logging.config
from pathlib import Path

import pytest

from israel_transport_api.log_filters import RedactApiKey


def make(msg, args):
    return logging.LogRecord('uvicorn.access', logging.INFO, __file__, 1, msg, args, None)


def test_access_log_args_tuple():
    r = make('%s - "%s %s HTTP/%s" %d',
             ('1.2.3.4:5', 'GET', '/mcp?api_key=ilt_secret&x=1', '1.1', 200))
    assert RedactApiKey().filter(r)
    out = r.getMessage()
    assert 'ilt_secret' not in out
    assert 'api_key=[REDACTED]&x=1' in out


def test_websocket_message_and_dict_args():
    r = make('"WebSocket /siri/track_vehicle/1/2?api_key=ilt_secret" [accepted]', None)
    RedactApiKey().filter(r)
    assert 'ilt_secret' not in r.getMessage()
    r = make('%(url)s', ({'url': '/x?api_key=ilt_secret'},))
    RedactApiKey().filter(r)
    assert r.getMessage() == '/x?api_key=[REDACTED]'


@pytest.mark.parametrize('query, expected', [
    ('api%5Fkey=ilt_secret', 'api%5Fkey=[REDACTED]'),
    ('api_%6Bey=ilt_secret', 'api_%6Bey=[REDACTED]'),
    ('API_KEY=ilt_secret', 'API_KEY=[REDACTED]'),
    ('x=1&api%5fkey=ilt_secret&y=2', 'x=1&api%5fkey=[REDACTED]&y=2'),
    ('api_key=ilt%2Bsecret', 'api_key=[REDACTED]'),
    ("api_key='ilt_secret'", 'api_key=[REDACTED]'),
    ('api_key="ilt_secret"', 'api_key=[REDACTED]'),
    ("'api_key'=ilt_secret", "'api_key'=[REDACTED]"),
    ('apiKey=ilt_secret', 'apiKey=[REDACTED]'),
    ('api-key=ilt_secret', 'api-key=[REDACTED]'),
    ('api_key[]=ilt_secret', 'api_key[]=[REDACTED]'),
])
def test_any_spelling_and_any_value_shape_is_redacted(query, expected):
    r = make('%s - "%s %s HTTP/%s" %d', ('1.2.3.4:5', 'GET', f'/mcp?{query}', '1.1', 401))
    RedactApiKey().filter(r)
    out = r.getMessage()
    assert 'secret' not in out
    assert f'/mcp?{expected} HTTP/1.1' in out


def test_quoted_key_in_websocket_line_is_redacted():
    r = make("""('1.2.3.4', 5) - "WebSocket /siri/track_vehicle/1/2?api_key='ilt_secret'" 403""", None)
    RedactApiKey().filter(r)
    assert 'secret' not in r.getMessage()


def test_other_params_untouched():
    r = make('%s', ('/stop/near?lat=32.1&lon=34.8&radius=500',))
    RedactApiKey().filter(r)
    assert r.getMessage() == '/stop/near?lat=32.1&lon=34.8&radius=500'


def test_logger_config_loads_through_dictconfig():
    cfg = json.loads((Path(__file__).parent.parent / 'uvicorn_logger.json').read_text())
    logging.config.dictConfig(cfg)
    assert any(isinstance(f, RedactApiKey) for f in logging.getLogger().handlers[0].filters)
    access = logging.getLogger('uvicorn.access').handlers[0]
    assert any(isinstance(f, RedactApiKey) for f in access.filters)
