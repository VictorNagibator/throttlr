"""Time sources.

Rate limiting is all about time, and code that calls ``time.time()`` directly is
painful to test: you end up with ``sleep()`` in tests, slow suites and flaky
timing assertions. throttlr instead receives time through the tiny
:class:`Clock` protocol, so tests can inject a :class:`ManualClock` and move
time forward instantly and deterministically.

Note:
    This applies to in-process backends only. Distributed backends such as
    Redis read the time *on the server* (``TIME`` command) so that clock skew
    between application hosts can never let a client bypass a limit.
"""

from __future__ import annotations

import time
from typing import Protocol, runtime_checkable

__all__ = ["Clock", "ManualClock", "MonotonicClock"]


@runtime_checkable
class Clock(Protocol):
    """Anything that can tell the current time in seconds."""

    def now(self) -> float:
        """Return the current time in seconds.

        Only differences between two readings are meaningful: the absolute value
        (epoch, boot time, zero) is up to the implementation.
        """
        ...


class MonotonicClock:
    """Production clock based on :func:`time.monotonic`.

    Monotonic time never jumps backwards (unlike wall-clock time, which NTP or
    a user can change), which is exactly what interval arithmetic needs.
    """

    __slots__ = ()

    def now(self) -> float:
        """Return monotonic time in seconds."""
        return time.monotonic()

    def __repr__(self) -> str:
        return "MonotonicClock()"


class ManualClock:
    """A clock that only moves when told to: the backbone of fast, exact tests.

    Example:
        >>> clock = ManualClock()
        >>> clock.now()
        0.0
        >>> clock.advance(1.5)
        >>> clock.now()
        1.5
    """

    __slots__ = ("_now",)

    def __init__(self, start: float = 0.0) -> None:
        self._now = float(start)

    def now(self) -> float:
        """Return the current (frozen) time."""
        return self._now

    def advance(self, seconds: float) -> None:
        """Move time forward.

        Args:
            seconds: How far to move. Must be non-negative: time travel to the
                past would break every algorithm's invariants.

        Raises:
            ValueError: If ``seconds`` is negative.
        """
        if seconds < 0:
            raise ValueError(f"cannot move time backwards (got {seconds})")
        self._now += seconds

    def __repr__(self) -> str:
        return f"ManualClock(now={self._now!r})"
