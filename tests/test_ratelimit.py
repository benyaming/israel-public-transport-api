import asyncio
import logging

from israel_transport_api.auth import ratelimit
from israel_transport_api.auth import store as store_mod
from israel_transport_api.auth.ratelimit import SlidingWindowLimiter, anonymous_limiter, log_minute_summary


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


def test_summary_job_runs_on_the_event_loop():
    # AsyncIOScheduler runs plain functions in a thread pool; only a coroutine runs on the
    # loop that owns the limiter state.
    assert asyncio.iscoroutinefunction(log_minute_summary)


async def test_log_minute_summary(caplog):
    caplog.set_level(logging.WARNING, logger='auth')
    await log_minute_summary()
    assert caplog.records == []
    for _ in range(3):
        anonymous_limiter.note_rejection('rest', '1.1.1.1')
    anonymous_limiter.note_rejection('mcp', '2.2.2.2')
    store_mod._dropped_anonymous = 12
    await log_minute_summary()
    assert len(caplog.records) == 1
    rec = caplog.records[0]
    assert rec.levelno == logging.WARNING
    assert rec.getMessage() == (
        'Anonymous rate limit: 4 requests refused in the last minute (rest 3, mcp 1) from 2 clients; '
        'usage writes dropped: keyed 0, anonymous 12')
    caplog.clear()
    await log_minute_summary()
    assert caplog.records == []
    assert ratelimit.WINDOW_SECONDS == 60
