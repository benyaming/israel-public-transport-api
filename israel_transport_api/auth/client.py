import re

_UNSAFE = re.compile(r'[^a-z0-9._-]')
_FIRST_TOKEN = re.compile(r'^[^/\s]*')


def normalize_client(user_agent: str | None) -> str:
    """Reduce a User-Agent to its product family; the raw value is never stored."""
    if not user_agent:
        return 'unknown'
    token = _FIRST_TOKEN.match(user_agent.strip()).group(0).lower()
    token = _UNSAFE.sub('', token)[:32]
    return token or 'unknown'
