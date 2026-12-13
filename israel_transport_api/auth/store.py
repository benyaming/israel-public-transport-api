import asyncio
import hashlib
import logging
import secrets
from typing import Mapping, Protocol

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
    """Key store on dedicated psycopg async pools (never the shared GTFS connection).

    ``auth_pool`` serves the request path (authenticate, is_active) with a short checkout
    timeout, so a slow DB fails closed quickly. ``usage_pool`` only serves background usage
    writes, so they can never starve authentication.
    """

    def __init__(self, auth_pool, usage_pool):
        self.auth_pool = auth_pool
        self.usage_pool = usage_pool

    async def authenticate(self, key: str) -> int | None:
        async with self.auth_pool.connection() as conn:
            cur = await conn.execute(sql.AUTHENTICATE, (hash_key(key),))
            row = await cur.fetchone()
        return row[0] if row else None

    async def is_active(self, key_id: int) -> bool:
        async with self.auth_pool.connection() as conn:
            cur = await conn.execute(sql.IS_ACTIVE, (key_id,))
            return await cur.fetchone() is not None

    async def record_usage(
            self, key_id: int, channel: str, endpoint: str, client: str, auth_via: str, error: bool
    ) -> None:
        async with self.usage_pool.connection() as conn:
            await conn.execute(sql.RECORD_USAGE, (key_id, channel, endpoint, client, auth_via, int(error)))
            if key_id != ANONYMOUS_KEY_ID:
                await conn.execute(sql.TOUCH_KEY, (key_id,))


USAGE_WRITE_TIMEOUT = 2

# Strong refs: the loop keeps only weak references to tasks, and these must survive
# the request (or WebSocket) that scheduled them.
_pending_writes: set[asyncio.Task] = set()

# The usage pool has 2 connections and each write times out after 2 s, so tasks queue only
# while the DB is stalled; past these counts the counts are being lost anyway and unbounded
# tasks would just grow memory. Anonymous writes stop at half so keyed traffic keeps its counts.
MAX_PENDING_WRITES = 1000
ANONYMOUS_PENDING_WRITES = 500

_dropped_keyed = 0
_dropped_anonymous = 0


def take_dropped_writes() -> tuple[int, int]:
    """Return (keyed, anonymous) usage writes dropped by the cap since the last call, and reset."""
    global _dropped_keyed, _dropped_anonymous
    result = (_dropped_keyed, _dropped_anonymous)
    _dropped_keyed = _dropped_anonymous = 0
    return result


async def log_dropped_writes() -> None:
    """Once a minute: one WARNING if the pending-write cap dropped usage counts.

    A coroutine so AsyncIOScheduler runs it on the event loop, next to the writers.
    """
    keyed, anonymous = take_dropped_writes()
    if keyed or anonymous:
        logger.warning(
            'Usage writes dropped in the last minute (usage DB stalled?): keyed %d, anonymous %d',
            keyed, anonymous,
        )


async def _write(store: KeyStore, args: tuple) -> None:
    try:
        async with asyncio.timeout(USAGE_WRITE_TIMEOUT):  # covers pool checkout too
            await store.record_usage(*args)
    except TimeoutError:
        logger.warning('Usage write timed out (key %s, %s %s)', args[0], args[1], args[2])
    except Exception:
        logger.exception('Failed to record API key usage for %s %s', args[1], args[2])


def safe_record_usage(
        store: KeyStore, state: Mapping, channel: str, endpoint: str, error: bool = False
) -> None:
    """Schedule a usage write and return at once.

    ``state`` is the ``scope["state"]`` dict the auth middleware filled (``api_key_id``,
    ``auth_via``, ``client``); Starlette's ``request.state`` wraps the same dict. The write
    runs in its own task, outside the caller's cancel scope: it never delays a response and
    a client disconnect does not drop it. Failures are logged, never raised.
    """
    key_id = state.get('api_key_id')
    if key_id is None:
        return
    global _dropped_keyed, _dropped_anonymous
    anonymous = key_id == ANONYMOUS_KEY_ID
    if len(_pending_writes) >= MAX_PENDING_WRITES or (anonymous and len(_pending_writes) >= ANONYMOUS_PENDING_WRITES):
        if anonymous:
            _dropped_anonymous += 1
        else:
            _dropped_keyed += 1
        return
    args = (key_id, channel, endpoint, state.get('client', 'unknown'), state.get('auth_via', 'anonymous'), error)
    task = asyncio.get_running_loop().create_task(_write(store, args))
    _pending_writes.add(task)
    task.add_done_callback(_pending_writes.discard)


async def drain_usage_writes(timeout: float = 5) -> None:
    """Wait (bounded) for scheduled usage writes; call before closing the pools."""
    pending = list(_pending_writes)
    if pending:
        await asyncio.wait(pending, timeout=timeout)
