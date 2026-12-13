"""A local deny-cache: refuse already-blocked clients without asking the backend.

During an attack, or when a misbehaving client hammers an endpoint, most
requests come from keys that are already over their limit, and every one of
them costs a round trip to Redis just to hear "no" again. A denial says when
the client may come back (``retry_after``), so the answer is known in advance:
the cache remembers each denied rate until then and answers locally::

    limiter = Limiter(backend, deny_cache=DenyCache())

The cache only ever repeats a denial the backend gave. That is exact as long
as capacity is only consumed: no algorithm admits a request of the same cost,
or more, before ``retry_after`` (a property test checks this). Capacity can
come back early only through a reservation refund. Refunds made through the
same limiter clear the affected entries; a refund made by another process is
not seen, so its client may be denied locally for at most the rest of its
``retry_after``.

The cache lives in the process: each worker learns denials on its own, and
memory is bounded by ``max_size`` entries.
"""

from __future__ import annotations

import threading
from collections.abc import Sequence
from typing import NamedTuple

from throttlr.backends.base import Check
from throttlr.clock import Clock, MonotonicClock
from throttlr.rate import Rate
from throttlr.result import RateLimitResult

__all__ = ["DenyCache"]


class _Entry(NamedTuple):
    until: float  # local time at which a request of `cost` may pass again
    reset_until: float  # local time at which the rate is fully replenished
    cost: int  # the denied cost: smaller requests may pass earlier
    remaining: int
    rate: Rate


class DenyCache:
    """Remembers denials until their ``retry_after`` and repeats them locally.

    Pass one to :class:`~throttlr.Limiter` (``deny_cache=DenyCache()``). An
    instance may be shared by several limiters: entries are keyed by storage
    key, which already includes the limiter's prefix and algorithm.

    Args:
        max_size: The most denied rates to remember. When full, the oldest
            entry makes room for the new one.
        clock: Time source for expiry. Defaults to
            :class:`~throttlr.MonotonicClock`; use a
            :class:`~throttlr.ManualClock` in tests. Only durations matter, so
            it does not need to agree with the backend's clock.

    Example:
        >>> from throttlr import Limiter
        >>> limiter = Limiter(deny_cache=DenyCache(max_size=50_000))
    """

    __slots__ = ("_clock", "_entries", "_lock", "_max_size")

    def __init__(self, *, max_size: int = 10_000, clock: Clock | None = None) -> None:
        if isinstance(max_size, bool) or not isinstance(max_size, int) or max_size < 1:
            raise ValueError(f"max_size must be a positive int, got {max_size!r}")
        self._max_size = max_size
        self._clock: Clock = clock if clock is not None else MonotonicClock()
        self._entries: dict[str, _Entry] = {}
        # Every operation is a few dictionary steps; the lock makes them safe
        # when one cache is shared between threads.
        self._lock = threading.Lock()

    @property
    def max_size(self) -> int:
        """The most denied rates the cache remembers."""
        return self._max_size

    def lookup(self, checks: Sequence[Check], cost: int) -> RateLimitResult | None:
        """Return the cached denial for a request, or ``None`` to ask the backend.

        A request is denied locally if any of its rates has a live entry for
        the same cost or less. When several do, the one with the longest
        ``retry_after`` is reported, as the backend would. For a request
        costing more than the cached one, ``retry_after`` is a lower bound:
        the client may be denied again when it comes back.
        """
        now = self._clock.now()
        found: _Entry | None = None
        with self._lock:
            for check in checks:
                entry = self._entries.get(check.key)
                if entry is None:
                    continue
                if entry.until <= now:
                    del self._entries[check.key]
                elif cost >= entry.cost and (found is None or entry.until > found.until):
                    found = entry
        if found is None:
            return None
        return RateLimitResult(
            allowed=False,
            limit=found.rate.limit,
            remaining=found.remaining,
            reset_after=max(0.0, found.reset_until - now),
            retry_after=found.until - now,
            rate=found.rate,
        )

    def store(self, checks: Sequence[Check], results: Sequence[RateLimitResult], cost: int) -> None:
        """Remember every denied rate of a backend decision.

        Args:
            checks: The checks of the request.
            results: The backend's per-check results, in the order of ``checks``.
            cost: The cost of the request.
        """
        now = self._clock.now()
        with self._lock:
            for check, result in zip(checks, results, strict=True):
                if result.allowed or result.retry_after <= 0:
                    continue
                self._entries.pop(check.key, None)  # re-insert at the end: newest
                if len(self._entries) >= self._max_size:
                    self._evict()
                self._entries[check.key] = _Entry(
                    until=now + result.retry_after,
                    reset_until=now + result.reset_after,
                    cost=cost,
                    remaining=result.remaining,
                    rate=check.rate,
                )

    def forget(self, checks: Sequence[Check]) -> None:
        """Drop the entries of these checks, e.g. after a refund freed capacity."""
        with self._lock:
            for check in checks:
                self._entries.pop(check.key, None)

    def clear(self) -> None:
        """Drop every entry."""
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        return len(self._entries)

    def _evict(self) -> None:
        """Make room for one entry by dropping the oldest.

        Not a scan for expired entries first: when the cache is full of live
        entries (many clients blocked at once, the case it exists for), that
        would cost a pass over every entry on every denial. Expired entries
        are dropped when read, and the oldest entry is the likeliest to have
        expired anyway.
        """
        del self._entries[next(iter(self._entries))]

    def __repr__(self) -> str:
        return f"DenyCache(max_size={self._max_size}, size={len(self._entries)})"
