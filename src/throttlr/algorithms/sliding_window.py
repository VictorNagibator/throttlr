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
        window = float(math.floor(now / period))

        # Roll the stored counters forward to the current window.
        current = previous = 0.0
        if state is not None:
            stored_window, stored_current, stored_previous = state
            if stored_window == window:
                current, previous = stored_current, stored_previous
            elif stored_window == window - 1:
                # The stored "current" window is now the previous one.
                previous = stored_current

        # Clamp: float noise may put `now` a hair outside its window.
        elapsed = min(period, max(0.0, now - window * period))
        # Share of the previous window still inside the sliding window.
        weight = 1.0 - elapsed / period
        estimate = previous * weight + current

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

    def __repr__(self) -> str:
        return "SlidingWindow()"
