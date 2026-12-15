"""In-process backend.

State lives in a dictionary inside the current process. It is the right choice
for single-process services, scripts, tests and as a local first line of
defence, but it is **not shared** between processes or hosts: with four
Uvicorn workers every worker enforces its own copy of the limit. Use the Redis
backend for that.
"""

from __future__ import annotations

import threading
from collections.abc import Sequence

from throttlr.algorithms.base import Algorithm, State
from throttlr.backends.base import Check, Outcome, peek_result
from throttlr.clock import Clock, MonotonicClock

__all__ = ["MemoryBackend"]


class MemoryBackend:
    """Thread-safe and asyncio-safe in-memory storage with automatic expiry.

    Args:
        clock: Time source. Defaults to :class:`~throttlr.MonotonicClock`;
            pass a :class:`~throttlr.ManualClock` in tests.
        sweep_every: Run a full expiry sweep after this many ``apply`` calls.
            Expired entries are also dropped lazily whenever they are read,
            so the sweep only exists to reclaim memory from keys that are
            never seen again (e.g. one-off IP addresses).

    Concurrency:
        ``apply`` contains no ``await`` between reading and writing state, so
        within one event loop it is atomic by construction. A
        :class:`threading.Lock` additionally makes it safe when the same
        backend is shared between threads (or several event loops in
        different threads). The critical section is a few dictionary
        operations, so the lock is never held for long.
    """

    __slots__ = ("_clock", "_data", "_lock", "_ops", "_sweep_every")

    def __init__(self, *, clock: Clock | None = None, sweep_every: int = 10_000) -> None:
        if sweep_every < 1:
            raise ValueError(f"sweep_every must be >= 1, got {sweep_every}")
        self._clock: Clock = clock if clock is not None else MonotonicClock()
        self._sweep_every = sweep_every
        # key -> (state, expires_at)
        self._data: dict[str, tuple[State, float]] = {}
        self._lock = threading.Lock()
        self._ops = 0

    async def apply(
        self,
        algorithm: Algorithm,
        checks: Sequence[Check],
        cost: int,
    ) -> Outcome:
        """Evaluate all checks and commit their new state only if all admit the request."""
        with self._lock:
            now = self._clock.now()

            # Phase 1: evaluate every rate against its current state, writing nothing.
            decisions = []
            for check in checks:
                entry = self._data.get(check.key)
                state = entry[0] if entry is not None and entry[1] > now else None
                decisions.append(algorithm.evaluate(state, check.rate, cost, now))

            # Phase 2: commit everything or nothing. This is what keeps a
            # request rejected by "1000/day" from eating a "10/second" token.
            if all(d.allowed for d in decisions):
                for check, decision in zip(checks, decisions, strict=True):
                    self._data[check.key] = (decision.state, now + decision.ttl)

            self._ops += 1
            if self._ops % self._sweep_every == 0:
                self._sweep(now)

        results = [d.to_result(c.rate) for c, d in zip(checks, decisions, strict=True)]
        return Outcome(results, now)

    async def peek(
        self,
        algorithm: Algorithm,
        checks: Sequence[Check],
        cost: int,
    ) -> Outcome:
        """Evaluate all checks without storing anything."""
        with self._lock:
            now = self._clock.now()
            results = []
            for check in checks:
                entry = self._data.get(check.key)
                state = entry[0] if entry is not None and entry[1] > now else None
                results.append(peek_result(algorithm, state, check.rate, cost, now))
        return Outcome(results, now)

    async def adjust(
        self,
        algorithm: Algorithm,
        checks: Sequence[Check],
        delta: int,
        charged_at: float,
    ) -> Outcome:
        """Apply a correction to every check and store the result unconditionally."""
        with self._lock:
            now = self._clock.now()
            decisions = []
            for check in checks:
                entry = self._data.get(check.key)
                state = entry[0] if entry is not None and entry[1] > now else None
                decision = algorithm.adjust(state, check.rate, delta, now, charged_at)
                self._data[check.key] = (decision.state, now + decision.ttl)
                decisions.append(decision)

        results = [d.to_result(c.rate) for c, d in zip(checks, decisions, strict=True)]
        return Outcome(results, now)

    async def reset(self, keys: Sequence[str]) -> None:
        """Forget the state stored under ``keys``."""
        with self._lock:
            for key in keys:
                self._data.pop(key, None)

    async def clear(self) -> None:
        """Forget all stored state."""
        with self._lock:
            self._data.clear()

    def __len__(self) -> int:
        """Number of stored keys, including expired ones not swept yet."""
        return len(self._data)

    def _sweep(self, now: float) -> None:
        """Delete expired entries. Must be called with the lock held."""
        expired = [key for key, (_, expires_at) in self._data.items() if expires_at <= now]
        for key in expired:
            del self._data[key]

    def __repr__(self) -> str:
        return f"MemoryBackend(clock={self._clock!r}, keys={len(self._data)})"
