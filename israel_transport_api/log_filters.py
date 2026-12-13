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
    # A bare `Key` is the upstream SIRI credential, which httpx logs in its request line.
    letters = _LETTERS.sub('', unquote_plus(raw_name).lower())
    return 'apikey' in letters or letters == 'key'


def _redact(match: re.Match) -> str:
    sep, name, _ = match.groups()
    return f'{sep}{name}={REDACTED}' if _is_key_name(name) else match.group(0)


def _scrub(value):
    if isinstance(value, str):
        return _PARAM.sub(_redact, value) if '=' in value else value
    if value is None or isinstance(value, (int, float)):
        return value
    # httpx logs its request URL as an httpx.URL, not a str. Swap such an arg for its
    # scrubbed text only when that text actually held a key, so other args keep their type.
    try:
        text = str(value)
    except Exception:
        return value
    if '=' not in text:
        return value
    scrubbed = _PARAM.sub(_redact, text)
    return scrubbed if scrubbed != text else value


class RedactApiKey(logging.Filter):
    """Mask the value of any ``api_key``-like or bare ``Key`` query param in log messages and their args."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = _scrub(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(_scrub(a) for a in record.args)
        elif isinstance(record.args, dict):
            record.args = {k: _scrub(v) for k, v in record.args.items()}
        return True
