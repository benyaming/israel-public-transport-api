import asyncio
import hashlib
import logging
import secrets
from typing import Protocol

from israel_transport_api.auth import sql

logger = logging.getLogger('auth')

KEY_PREFIX = 'ilt_'
ANONYMOUS_KEY_ID = 0


def generate_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def key_display_prefix(key: str) -> str:
    return key[:12]


class KeyStore(Protocol):
    async def authenticate(self, key: str) -> int | None: ...

    async def is_active(self, key_id: int) -> bool: ...

    async def record_usage(
            self, key_id: int, channel: str, endpoint: str, client: str, auth_via: str, error: bool
    ) -> None: ...


class PgKeyStore:
    """Key store on a dedicated psycopg async pool (never the shared GTFS connection)."""

    def __init__(self, pool):
        self.pool = pool

    async def authenticate(self, key: str) -> int | None:
        async with self.pool.connection() as conn:
            cur = await conn.execute(sql.AUTHENTICATE, (hash_key(key),))
            row = await cur.fetchone()
        return row[0] if row else None

    async def is_active(self, key_id: int) -> bool:
        if key_id == ANONYMOUS_KEY_ID:
            from israel_transport_api.config import env
            return env.ALLOW_ANONYMOUS
        async with self.pool.connection() as conn:
            cur = await conn.execute(sql.IS_ACTIVE, (key_id,))
            return await cur.fetchone() is not None

    async def record_usage(
            self, key_id: int, channel: str, endpoint: str, client: str, auth_via: str, error: bool
    ) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(sql.RECORD_USAGE, (key_id, channel, endpoint, client, auth_via, int(error)))


USAGE_WRITE_TIMEOUT = 2

# Strong refs: the loop keeps only weak references to tasks, and these must survive
# the request (or WebSocket) that scheduled them.
_pending_writes: set[asyncio.Task] = set()


async def _write(store: KeyStore, args: tuple) -> None:
    try:
        async with asyncio.timeout(USAGE_WRITE_TIMEOUT):  # covers pool checkout too
            await store.record_usage(*args)
    except Exception:
        logger.exception('Failed to record API key usage for %s %s', args[1], args[2])


async def safe_record_usage(
        store: KeyStore, state, channel: str, endpoint: str, error: bool = False
) -> None:
    """Schedule a usage write for the identity in ``state`` and return at once.

    The write runs in its own task, outside the caller's cancel scope: it never delays a
    response and a client disconnect does not drop it. Failures are logged, never raised.
    """
    def get(name, default=None):
        if isinstance(state, dict):
            return state.get(name, default)
        return getattr(state, name, default)

    key_id = get('api_key_id')
    if key_id is None:
        return
    args = (key_id, channel, endpoint, get('client', 'unknown'), get('auth_via', 'anonymous'), error)
    task = asyncio.get_running_loop().create_task(_write(store, args))
    _pending_writes.add(task)
    task.add_done_callback(_pending_writes.discard)


async def drain_usage_writes(timeout: float = 5) -> None:
    """Wait (bounded) for scheduled usage writes; call before closing the pool."""
    pending = list(_pending_writes)
    if pending:
        await asyncio.wait(pending, timeout=timeout)
