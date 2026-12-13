import json
import logging
import re
from typing import Callable
from urllib.parse import unquote_plus

from fastapi.routing import APIRoute

from israel_transport_api.auth.client import normalize_client
from israel_transport_api.auth.paths import route_path
from israel_transport_api.auth.ratelimit import SlidingWindowLimiter, anonymous_limiter, client_key
from israel_transport_api.auth.store import ANONYMOUS_KEY_ID, KeyStore, safe_record_usage
from israel_transport_api.config import env

logger = logging.getLogger('auth')

# Served without a key and never counted: the Swagger UI page and what it loads.
PUBLIC_PATHS = frozenset({'/', '/openapi.json', '/redoc', '/docs/oauth2-redirect'})

_BEARER = re.compile(r'^bearer\s+(.*)$', re.IGNORECASE)


def extract_credential(scope) -> tuple[str | None, str] | None:
    """Find the credential: Bearer, then X-API-Key, then ``api_key`` query param.

    Returns None when no credential-like input is present at all, ``(value, via)`` for the
    first usable one, and ``(None, via)`` when something was sent but none of it is usable
    (empty value, non-Bearer Authorization scheme): that is an invalid credential.
    """
    headers = {k.lower(): v for k, v in scope.get('headers', [])}
    seen_via = None
    auth = headers.get(b'authorization')
    if auth is not None:
        seen_via = 'bearer'
        m = _BEARER.match(auth.decode('latin-1').strip())
        if m and m.group(1).strip():
            return m.group(1).strip(), 'bearer'
    x_key = headers.get(b'x-api-key')
    if x_key is not None:
        seen_via = seen_via or 'x-api-key'
        if x_key.decode('latin-1').strip():
            return x_key.decode('latin-1').strip(), 'x-api-key'
    # Parse the raw query: only the literal name `api_key` counts (never a percent-encoded
    # spelling), which is exactly what the log redactor matches.
    for piece in scope.get('query_string', b'').decode('latin-1').split('&'):
        name, _, raw = piece.partition('=')
        if name == 'api_key':
            seen_via = seen_via or 'query'
            value = unquote_plus(raw).strip()
            if value:
                return value, 'query'
    return None if seen_via is None else (None, seen_via)


def _user_agent(scope) -> str | None:
    for k, v in scope.get('headers', []):
        if k.lower() == b'user-agent':
            return v.decode('latin-1')
    return None


class ApiKeyAuthMiddleware:
    """Pure-ASGI API key enforcement and usage counting (no BaseHTTPMiddleware: /mcp streams)."""

    def __init__(self, app, store_getter: Callable[[], KeyStore], limiter: SlidingWindowLimiter | None = None):
        self.app = app
        self.store_getter = store_getter
        self.limiter = limiter or anonymous_limiter

    async def __call__(self, scope, receive, send):
        if scope['type'] not in ('http', 'websocket'):
            return await self.app(scope, receive, send)
        if scope['type'] == 'http' and route_path(scope) in PUBLIC_PATHS:
            return await self.app(scope, receive, send)

        try:
            store = self.store_getter()
            cred = extract_credential(scope)
            if cred is None:
                # Only an HTTP request with no credential-like input at all may be anonymous,
                # and only within the per-IP rate limit.
                auth_via = 'anonymous'
                key_id = None
                limit = env.ANONYMOUS_RATE_LIMIT
                if scope['type'] == 'http' and limit > 0:
                    ip = client_key(scope['client'][0]) if scope.get('client') else 'unknown'
                    retry = self.limiter.hit(ip, limit)
                    if retry is not None:
                        path = route_path(scope)
                        channel = 'mcp' if path == '/mcp' or path.startswith('/mcp/') else 'rest'
                        self.limiter.note_rejection(channel, ip)
                        return await self._rate_limited(send, limit, retry)
                    key_id = ANONYMOUS_KEY_ID
            else:
                key_id = await store.authenticate(cred[0]) if cred[0] else None
                auth_via = cred[1]
        except Exception:
            logger.exception('API key lookup failed')
            return await self._reject(scope, send, unavailable=True)

        if key_id is None:
            return await self._reject(scope, send)

        client = normalize_client(_user_agent(scope))
        state = scope.setdefault('state', {})
        state['api_key_id'] = key_id
        state['auth_via'] = auth_via
        state['client'] = client

        if scope['type'] != 'http':
            return await self.app(scope, receive, send)

        status = None

        async def send_wrapper(message):
            nonlocal status
            if message['type'] == 'http.response.start':
                status = message['status']
                # A key-protected response must never be served from a shared cache to a
                # caller without a key, nor after the key is revoked.
                headers = list(message.get('headers', []))
                if not any(k.lower() == b'cache-control' for k, _ in headers):
                    headers.append((b'cache-control', b'private, no-store'))
                    message = {**message, 'headers': headers}
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            # Only matched FastAPI routes are counted, by template (bounded cardinality).
            # The MCP mount counts per tool itself; 404s have no route and are skipped.
            route = scope.get('route')
            if isinstance(route, APIRoute):
                safe_record_usage(
                    store, state, 'rest', f"{scope['method']} {route.path}",
                    error=status is None or status >= 400,
                )

    @staticmethod
    async def _reject(scope, send, unavailable: bool = False):
        if scope['type'] == 'websocket':
            await send({'type': 'websocket.close', 'code': 1011 if unavailable else 1008})
            return
        if unavailable:
            status, detail, extra = 503, 'Authentication service unavailable', []
        else:
            status, detail = 401, 'Invalid or missing API key'
            extra = [(b'www-authenticate', b'Bearer')]
        body = json.dumps({'detail': detail}).encode()
        await send({
            'type': 'http.response.start',
            'status': status,
            'headers': [
                (b'content-type', b'application/json'), (b'content-length', str(len(body)).encode()),
                (b'cache-control', b'private, no-store'), *extra,
            ],
        })
        await send({'type': 'http.response.body', 'body': body})

    @staticmethod
    async def _rate_limited(send, limit: int, retry_after: int):
        body = json.dumps({
            'detail': f'Rate limit exceeded: {limit} requests per minute without an API key. '
                      f'Send an API key for more.'
        }).encode()
        await send({
            'type': 'http.response.start',
            'status': 429,
            'headers': [
                (b'content-type', b'application/json'), (b'content-length', str(len(body)).encode()),
                (b'retry-after', str(retry_after).encode()), (b'cache-control', b'private, no-store'),
            ],
        })
        await send({'type': 'http.response.body', 'body': body})
