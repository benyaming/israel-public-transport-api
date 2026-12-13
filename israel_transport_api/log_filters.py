import logging
import re
from urllib.parse import unquote_plus

# One query parameter: its name and its value, as they appear raw in a logged URL.
_PARAM = re.compile(r'''(^|[?&])([^=&?\s"'#]+)=([^&\s"'#]*)''')
REDACTED = '[REDACTED]'


def _is_key_name(raw_name: str) -> bool:
    # Decode before comparing, so `api%5Fkey` or `API_KEY` cannot slip a key past the
    # filter even though only the literal name authenticates (the request then gets 401
    # but its key is still valid).
    return unquote_plus(raw_name).strip().lower() == 'api_key'


def _redact(match: re.Match) -> str:
    sep, name, _ = match.groups()
    return f'{sep}{name}={REDACTED}' if _is_key_name(name) else match.group(0)


def _scrub(value):
    if not isinstance(value, str) or '=' not in value:
        return value
    return _PARAM.sub(_redact, value)


class RedactApiKey(logging.Filter):
    """Replace the value of ``api_key`` query params (however spelled) in log messages."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = _scrub(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(_scrub(a) for a in record.args)
        elif isinstance(record.args, dict):
            record.args = {k: _scrub(v) for k, v in record.args.items()}
        return True
