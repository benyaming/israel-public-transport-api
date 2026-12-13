import inspect
import logging

import pytest

from israel_transport_api.auth import ratelimit
from israel_transport_api.auth import store as store_mod
from israel_transport_api.auth.ratelimit import (
    SlidingWindowLimiter, anonymous_limiter, client_key, log_minute_summary,
)


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def make(**kw):
    clock = Clock()
    return SlidingWindowLimiter(clock=clock, **kw), clock


def test_admits_exactly_n_then_retry_after():
    lim, clock = make()
    for _ in range(3):
        assert lim.hit('a', 3) is None
        clock.t += 1
    # oldest at 1000, now 1003 -> 57 s left
    assert lim.hit('a', 3) == 57


def test_boundary():
    lim, clock = make()
    assert lim.hit('a', 1) is None
    clock.t = 1000 + 60 - 0.001
    assert lim.hit('a', 1) == 1
    clock.t = 1000 + 60
    assert lim.hit('a', 1) is None


def test_refused_requests_do_not_extend_block():
    lim, clock = make()
    assert lim.hit('a', 2) is None
    clock.t += 10
    assert lim.hit('a', 2) is None
    for _ in range(100):
        clock.t += 0.1
        assert lim.hit('a', 2) is not None
    clock.t = 1060
    assert lim.hit('a', 2) is None  # oldest aged out despite the hammering


def test_clients_independent():
    lim, _ = make()
    assert lim.hit('a', 1) is None
    assert lim.hit('a', 1) is not None
    assert lim.hit('b', 1) is None


def test_full_table_refuses_new_client_and_sweeps_idle():
    lim, clock = make(max_clients=2)
    assert lim.hit('a', 5) is None
    assert lim.hit('b', 5) is None
    assert lim.hit('c', 5) == 60
    assert lim.hit('a', 5) is None  # existing clients still served
    clock.t += 60
    assert lim.hit('c', 5) is None  # idle ones swept to make room
    assert set(lim._hits) == {'c'}


def test_full_table_sweeps_at_most_once_per_interval(monkeypatch):
    lim, clock = make(max_clients=2)
    sweeps = []
    real_sweep = lim.sweep
    monkeypatch.setattr(lim, 'sweep', lambda: (sweeps.append(clock.t), real_sweep()))
    lim.hit('a', 5)
    lim.hit('b', 5)
    assert lim.hit('c', 5) == 60 and len(sweeps) == 1
    clock.t += ratelimit.MISS_SWEEP_INTERVAL - 0.001
    assert lim.hit('d', 5) == 60 and len(sweeps) == 1  # within the interval: O(1) refusal
    clock.t += 0.001
    assert lim.hit('e', 5) == 60 and len(sweeps) == 2  # interval elapsed: sweeps again


def test_aged_out_entry_freed_by_next_allowed_sweep(monkeypatch):
    lim, clock = make(max_clients=1)
    lim.hit('a', 5)                    # t=1000
    clock.t += 59.5
    assert lim.hit('b', 5) == 60       # sweep at 1059.5 frees nothing
    clock.t += 0.6                     # 'a' aged out at 1060, last sweep 0.6 s ago
    assert lim.hit('b', 5) == 60       # waits for the interval
    clock.t += 0.4
    assert lim.hit('b', 5) is None     # sweep allowed again, 'a' freed


def test_sweep_removes_idle_clients():
    lim, clock = make()
    lim.hit('a', 5)
    clock.t += 30
    lim.hit('b', 5)
    clock.t += 30
    lim.sweep()
    assert set(lim._hits) == {'b'}


def test_take_summary_counts_and_resets():
    lim, _ = make()
    lim.note_rejection('rest', 'a')
    lim.note_rejection('rest', 'a')
    lim.note_rejection('mcp', 'b')
    counts, clients = lim.take_summary()
    assert dict(counts) == {'rest': 2, 'mcp': 1} and clients == 2
    counts, clients = lim.take_summary()
    assert not counts and clients == 0


@pytest.mark.parametrize('job', [log_minute_summary, store_mod.log_dropped_writes])
def test_summary_jobs_run_on_the_event_loop(job):
    # AsyncIOScheduler runs plain functions in a thread pool; only a coroutine runs on the
    # loop that owns the limiter state and the write counters.
    assert inspect.iscoroutinefunction(job)


async def test_log_minute_summary(caplog):
    caplog.set_level(logging.WARNING, logger='auth')
    await log_minute_summary()
    assert caplog.records == []
    for _ in range(3):
        anonymous_limiter.note_rejection('rest', '1.1.1.1')
    anonymous_limiter.note_rejection('mcp', '2.2.2.2')
    store_mod._dropped_anonymous = 12  # reported by its own job, not this one
    await log_minute_summary()
    assert [r.getMessage() for r in caplog.records] == [
        'Anonymous rate limit: 4 requests refused in the last minute (rest 3, mcp 1) from 2 clients']
    assert caplog.records[0].levelno == logging.WARNING
    caplog.clear()
    await log_minute_summary()
    assert caplog.records == []
    assert ratelimit.WINDOW_SECONDS == 60


async def test_log_dropped_writes(caplog):
    caplog.set_level(logging.WARNING, logger='auth')
    await store_mod.log_dropped_writes()
    assert caplog.records == []
    store_mod._dropped_keyed, store_mod._dropped_anonymous = 2, 12
    await store_mod.log_dropped_writes()
    assert [r.getMessage() for r in caplog.records] == [
        'Usage writes dropped in the last minute (usage DB stalled?): keyed 2, anonymous 12']
    caplog.clear()
    await store_mod.log_dropped_writes()
    assert caplog.records == []


@pytest.mark.parametrize('ip,key', [
    ('1.2.3.4', '1.2.3.4'),
    ('2001:db8:1:2:aaaa::1', '2001:db8:1:2::/64'),
    ('2001:db8:1:2:ffff:ffff:ffff:ffff', '2001:db8:1:2::/64'),
    ('2001:db8:1:3::1', '2001:db8:1:3::/64'),
    ('::ffff:1.2.3.4', '1.2.3.4'),
    ('unknown', 'unknown'),
])
def test_client_key(ip, key):
    assert client_key(ip) == key
