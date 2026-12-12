"""Sliding window counter.

The approach popularised by Cloudflare: keep the counters of the current and
the previous fixed window, and estimate the traffic in the sliding window
``(now - period, now]`` by assuming the previous window's requests were spread
evenly::

    estimate = previous * (1 - elapsed / period) + current

where ``elapsed`` is the time since the current window started. A request is
admitted while ``estimate + cost`` stays within ``rate.limit``.

Trade-offs:
    + Removes most of the fixed window's boundary burst: a client that spent
      its limit at the end of one window gets only a trickle at the start of
      the next one.
    + Three numbers of state, regardless of the limit.
    - An approximation: if the previous window's traffic was bunched at its
      end, a sliding interval can briefly see more than ``limit`` (at most
      ``2 * limit`` in the worst case, far less on real traffic). Use
      :class:`SlidingLog` when the limit must be exact.
"""

from __future__ import annotations

import math

from throttlr.algorithms.base import EPSILON, Decision, State
from throttlr.rate import Rate

__all__ = ["SlidingWindow"]


class SlidingWindow:
    """Sliding window counter algorithm.

    State layout: ``(window_index, current, previous)``: the index of the
    window the counters belong to (``floor(now / period)``, as in
    :class:`FixedWindow`), the cost used in that window and in the one before.
    """

    __slots__ = ()

    name = "sliding_window"

    def evaluate(self, state: State | None, rate: Rate, cost: int, now: float) -> Decision:
        """Admit the request if the weighted estimate still has room for ``cost``."""
        limit, period = rate.limit, rate.period
        window, current, previous = _roll(state, period, now)
        elapsed = _elapsed(window, period, now)
        estimate = _estimate(current, previous, elapsed, period)

        if estimate + cost <= limit + EPSILON:
            current += cost
            # The new request keeps counting until the end of the *next*
            # window, when the current counter has fully slid out.
            reset_after = 2 * period - elapsed
            return Decision(
                allowed=True,
                remaining=max(0, math.floor(limit - estimate - cost + EPSILON)),
                reset_after=reset_after,
                retry_after=0.0,
                state=(window, current, previous),
                ttl=reset_after,
            )

        if current + cost <= limit + EPSILON:
            # The request fits into this window once enough of the previous
            # one has slid out: solve previous * weight' + current + cost = limit
            # for the elapsed time. Denied with room in `current` means
            # previous > 0, so the division is safe.
            target = period * (1.0 - (limit - current - cost) / previous)
            retry_after = target - elapsed
        else:
            # The current window alone is too full: wait for the next window,
            # where `current` becomes `previous` and decays the same way.
            fraction = 1.0 - (limit - cost) / current
            retry_after = (period - elapsed) + fraction * period

        # With an empty current window only the previous one still counts.
        reset_after = 2 * period - elapsed if current > 0 else period - elapsed
        return Decision(
            allowed=False,
            remaining=max(0, math.floor(limit - estimate + EPSILON)),
            reset_after=reset_after,
            retry_after=max(0.0, retry_after),
            state=(window, current, previous),
            ttl=reset_after,
        )

    def adjust(
        self, state: State | None, rate: Rate, delta: int, now: float, charged_at: float
    ) -> Decision:
        """Charge extra to the current window, or refund into the charged one.

        The charged window may by now be the *previous* one, which still
        counts with its weight, so the refund goes there; a refund for an
        older window is dropped.
        """
        limit, period = rate.limit, rate.period
        window, current, previous = _roll(state, period, now)
        charged_window = math.floor(charged_at / period)
        if delta >= 0:
            current += delta
        elif charged_window == window:
            current = max(0.0, current + delta)
        elif charged_window == window - 1:
            previous = max(0.0, previous + delta)

        elapsed = _elapsed(window, period, now)
        estimate = _estimate(current, previous, elapsed, period)
        if current > 0:
            reset_after = 2 * period - elapsed
        elif previous > 0:
            reset_after = period - elapsed
        else:
            reset_after = 0.0
        return Decision(
            allowed=True,
            remaining=max(0, math.floor(limit - estimate + EPSILON)),
            reset_after=reset_after,
            retry_after=0.0,
            state=(window, current, previous),
            ttl=reset_after,
        )

    def __repr__(self) -> str:
        return "SlidingWindow()"


def _roll(state: State | None, period: float, now: float) -> tuple[float, float, float]:
    """Return ``(window, current, previous)`` with the stored counters rolled forward to now."""
    window = float(math.floor(now / period))
    current = previous = 0.0
    if state is not None:
        stored_window, stored_current, stored_previous = state
        if stored_window == window:
            current, previous = stored_current, stored_previous
        elif stored_window == window - 1:
            # The stored "current" window is now the previous one.
            previous = stored_current
    return window, current, previous


def _elapsed(window: float, period: float, now: float) -> float:
    """Seconds since the current window started."""
    # Clamp: float noise may put `now` a hair outside its window.
    return min(period, max(0.0, now - window * period))


def _estimate(current: float, previous: float, elapsed: float, period: float) -> float:
    """Cost in the sliding window, assuming the previous window's was spread evenly."""
    # Share of the previous window still inside the sliding window.
    weight = 1.0 - elapsed / period
    return previous * weight + current
