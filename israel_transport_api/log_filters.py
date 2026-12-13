import logging
import re

_API_KEY = re.compile(r'''(api_key=)[^&\s"']+''')
REDACTED = r'\1[REDACTED]'


def _scrub(value):
    return _API_KEY.sub(REDACTED, value) if isinstance(value, str) else value


class RedactApiKey(logging.Filter):
    """Replace the value of ``api_key=`` query params in log messages and their args."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = _scrub(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(_scrub(a) for a in record.args)
        elif isinstance(record.args, dict):
            record.args = {k: _scrub(v) for k, v in record.args.items()}
        return True
