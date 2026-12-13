import collections
import ipaddress
import logging
import math
import time
from typing import Callable

logger = logging.getLogger('auth')

WINDOW_SECONDS = 60

_IPV6_SUBNET_MASK = ~((1 << 64) - 1)


def client_key(ip: str) -> str:
    """The budget key for a client address: IPv4 as is, IPv6 by its /64.

    Every address inside a /64 is free for its holder to use, so keying on the full address
    would let one host rotate addresses for unlimited budgets (and fill the client table).
    The whole /64 shares N: usually that is one subscriber, but on a shared Wi-Fi /64 the
    riders share the budget, just as they do behind an IPv4 NAT. IPv4-mapped IPv6 counts as
    the IPv4 address.
    """
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped:
            return str(addr.ipv4_mapped)
        return str(ipaddress.IPv6Network((int(addr) & _IPV6_SUBNET_MASK, 64)))
    return str(addr)

# Each tracked client holds at most N monotonic floats (N is a few dozen), so 10k clients
# is a few MB; far above the distinct anonymous IPs this service sees in a minute. When
# full, new anonymous IPs are refused (fail closed: keyed clients are unaffected).
MAX_TRACKED_CLIENTS = 10_000

# A sweep of a full table walks every entry (~0.45 ms at 10k); while the table is full of
# active clients a sweep frees nothing, so a stream of new clients would pay it on every
# refused request. Sweeping at most once a second keeps that to ~0.05% of one core, and the
# window is 60 s, so an entry that ages out waits at most 1 s longer to be freed.
MISS_SWEEP_INTERVAL = 1.0


class SlidingWindowLimiter:
    """Per-client sliding-window limiter; only accepted requests are recorded."""

    def __init__(
            self, window: float = WINDOW_SECONDS, max_clients: int = MAX_TRACKED_CLIENTS,
            clock: Callable[[], float] = time.monotonic,
    ):
        self.window = window
        self.max_clients = max_clients
        self.clock = clock
        self._hits: dict[str, collections.deque[float]] = {}
        self._last_sweep = float('-inf')
        self._rejections: collections.Counter = collections.Counter()
        self._rejected_clients: set[str] = set()

    def hit(self, client: str, limit: int) -> int | None:
        """Admit (None) or refuse (Retry-After seconds) one request from ``client``."""
        now = self.clock()
        dq = self._hits.get(client)
        if dq is not None:
            while dq and now - dq[0] >= self.window:
                dq.popleft()
            if not dq:
                del self._hits[client]
                dq = None
        if dq is None:
            if len(self._hits) >= self.max_clients:
                if now - self._last_sweep >= MISS_SWEEP_INTERVAL:
                    self.sweep()
                if len(self._hits) >= self.max_clients:
                    return int(self.window)
            if limit <= 0:
                return int(self.window)
            dq = self._hits[client] = collections.deque()
        if len(dq) < limit:
            dq.append(now)
            return None
        return max(1, math.ceil(dq[0] + self.window - now))

    def sweep(self) -> None:
        now = self.clock()
        self._last_sweep = now
        for client in [c for c, dq in self._hits.items() if not dq or now - dq[-1] >= self.window]:
            del self._hits[client]

    def note_rejection(self, channel: str, client: str) -> None:
        self._rejections[channel] += 1
        if len(self._rejected_clients) < self.max_clients:
            self._rejected_clients.add(client)

    def take_summary(self) -> tuple[collections.Counter, int]:
        counts, clients = self._rejections, len(self._rejected_clients)
        self._rejections = collections.Counter()
        self._rejected_clients = set()
        return counts, clients

    def reset(self) -> None:
        self._hits.clear()
        self._last_sweep = float('-inf')
        self._rejections = collections.Counter()
        self._rejected_clients = set()


anonymous_limiter = SlidingWindowLimiter()


async def log_minute_summary() -> None:
    """Once a minute: free idle clients and log one WARNING if anything was refused.

    A coroutine on purpose: AsyncIOScheduler runs plain functions in a thread pool, where
    this would iterate the limiter's dict while the event loop is changing it.
    """
    anonymous_limiter.sweep()
    counts, clients = anonymous_limiter.take_summary()
    total = sum(counts.values())
    if not total:
        return
    logger.warning(
        'Anonymous rate limit: %d requests refused in the last minute (rest %d, mcp %d) from %d clients',
        total, counts['rest'], counts['mcp'], clients,
    )
