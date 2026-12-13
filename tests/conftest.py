import os

# Env must exist before israel_transport_api.config is imported.
for _k, _v in {
    'SIRI_URL': 'http://siri.invalid',
    'GTFS_URL': 'http://gtfs.invalid',
    'API_KEY': 'upstream-key',
    'DB_DSN': 'postgresql://invalid/invalid',
    'SCHED_HOURS': '3',
    'SCHED_MINS': '0',
}.items():
    os.environ.setdefault(_k, _v)

import asyncio  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402

import pytest  # noqa: E402

from israel_transport_api.auth import store as store_mod  # noqa: E402
from israel_transport_api.auth.ratelimit import anonymous_limiter  # noqa: E402
from israel_transport_api.config import env  # noqa: E402


def settle(timeout=3.0):
    """Wait for scheduled usage writes from sync (TestClient) tests, whose loop is another thread's."""
    end = time.monotonic() + timeout
    while store_mod._pending_writes and time.monotonic() < end:
        time.sleep(0.01)


@pytest.fixture(autouse=True)
def _clean_pending_writes(monkeypatch):
    monkeypatch.setattr(env, 'ANONYMOUS_RATE_LIMIT', 0)
    anonymous_limiter.reset()
    store_mod.take_dropped_writes()
    store_mod._pending_writes.clear()
    yield
    store_mod._pending_writes.clear()
    anonymous_limiter.reset()
    store_mod.take_dropped_writes()


class FakeStore:
    """In-memory KeyStore: key string -> id; records usage rows as tuples."""

    def __init__(self, keys=None, revoked=()):
        self.keys = dict(keys or {'good': 1})
        self.revoked = set(revoked)
        self.usage = []
        self.fail_auth = False
        self.fail_usage = False
        self.fail_active = False
        self.gate = None  # threading.Event: record_usage blocks until it is set

    async def authenticate(self, key):
        if self.fail_auth:
            raise RuntimeError('db down')
        key_id = self.keys.get(key)
        return None if key_id is None or key_id in self.revoked else key_id

    async def is_active(self, key_id):
        if self.fail_active:
            raise RuntimeError('db down')
        return key_id not in self.revoked

    async def record_usage(self, key_id, channel, endpoint, client, auth_via, error):
        await asyncio.sleep(0)  # always yields, like a real DB round trip
        while self.gate is not None and not self.gate.is_set():
            await asyncio.sleep(0.005)
        if self.fail_usage:
            raise RuntimeError('db down')
        self.usage.append((key_id, channel, endpoint, client, auth_via, error))


@pytest.fixture
def store():
    return FakeStore()


def usage(store):
    """Usage rows recorded so far, after pending background writes have finished."""
    settle()
    return store.usage


def blocked_store(store):
    """Make the store's writes block until the returned event is set."""
    store.gate = threading.Event()
    return store.gate


def pending_writes():
    return [t for t in store_mod._pending_writes if not t.done()]
