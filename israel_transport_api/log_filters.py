import logging
import re
from urllib.parse import unquote_plus

# One query parameter as it appears raw in a logged URL. The value runs to the next '&'
# or whitespace (a raw query string never holds a space), quotes included, so a key
# wrapped in quotes or followed by the closing quote of a log line is masked whole.
_PARAM = re.compile(r'(^|[?&])([^=&?\s]+)=([^&\s]*)')
_LETTERS = re.compile(r'[^a-z]')
REDACTED = '[REDACTED]'


def _is_key_name(raw_name: str) -> bool:
    # Only the literal `api_key` authenticates, but a request spelling it any other way
    # (`api%5Fkey`, `API_KEY`, `'api_key'`, `apiKey`) still carries a valid key and gets
    # logged on its 401. Mask every spelling; over-masking a log line costs nothing.
    return 'apikey' in _LETTERS.sub('', unquote_plus(raw_name).lower())


def _redact(match: re.Match) -> str:
    sep, name, _ = match.groups()
    return f'{sep}{name}={REDACTED}' if _is_key_name(name) else match.group(0)


def _scrub(value):
    if not isinstance(value, str) or '=' not in value:
        return value
    return _PARAM.sub(_redact, value)


class RedactApiKey(logging.Filter):
    """Mask the value of any ``api_key``-like query param in log messages and their args."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = _scrub(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(_scrub(a) for a in record.args)
        elif isinstance(record.args, dict):
            record.args = {k: _scrub(v) for k, v in record.args.items()}
        return True
