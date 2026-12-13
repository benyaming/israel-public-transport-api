import json
import logging
import logging.config
from pathlib import Path

import httpx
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
    # httpx logs every request line, upstream SIRI `Key=` included, at INFO.
    assert logging.getLogger('httpx').getEffectiveLevel() == logging.WARNING
    assert not logging.getLogger('httpx').isEnabledFor(logging.INFO)


@pytest.mark.parametrize('query, masked', [
    ('Key=BG123&MonitoringRef=2', 'Key=[REDACTED]&MonitoringRef=2'),
    ('MonitoringRef=2&KEY=BG123', 'MonitoringRef=2&KEY=[REDACTED]'),
    ('key=BG123', 'key=[REDACTED]'),
])
def test_siri_key_param_is_redacted(query, masked):
    r = make('%s', (f'http://siri.test/json?{query}',))
    RedactApiKey().filter(r)
    assert r.getMessage() == f'http://siri.test/json?{masked}'


@pytest.mark.parametrize('query', ['monkey=1', 'keyword=x', 'keys=1&MonitoringRef=2', 'PreviewInterval=PT30M'])
def test_key_lookalikes_untouched(query):
    r = make('%s', (f'/x?{query}',))
    RedactApiKey().filter(r)
    assert r.getMessage() == f'/x?{query}'


def test_httpx_request_line_with_url_object_is_redacted():
    # The exact call shape of httpx's own INFO line: the URL is an httpx.URL, not a str.
    url = httpx.URL('http://siri.test/json', params={'Key': 'BG123', 'MonitoringRef': 2})
    r = logging.LogRecord('httpx', logging.INFO, __file__, 1, 'HTTP Request: %s %s "%s %d %s"',
                          ('GET', url, 'HTTP/1.1', 200, 'OK'), None)
    RedactApiKey().filter(r)
    out = r.getMessage()
    assert 'BG123' not in out
    assert out == 'HTTP Request: GET http://siri.test/json?Key=[REDACTED]&MonitoringRef=2 "HTTP/1.1 200 OK"'


def test_non_str_args_without_a_key_keep_their_type():
    url = httpx.URL('http://siri.test/json', params={'MonitoringRef': 2})
    r = make('%s %r %d', (url, url, 7))
    RedactApiKey().filter(r)
    assert r.args[0] is url and r.args[1] is url and r.args[2] == 7
