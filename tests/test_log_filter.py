import json
import logging
import logging.config
from pathlib import Path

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


def test_logger_config_loads_through_dictconfig():
    cfg = json.loads((Path(__file__).parent.parent / 'uvicorn_logger.json').read_text())
    logging.config.dictConfig(cfg)
    assert any(isinstance(f, RedactApiKey) for f in logging.getLogger().handlers[0].filters)
    access = logging.getLogger('uvicorn.access').handlers[0]
    assert any(isinstance(f, RedactApiKey) for f in access.filters)
