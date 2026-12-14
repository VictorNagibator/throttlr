"""Fixed window counter.

Time is cut into consecutive windows of ``rate.period`` seconds, aligned to the
clock's zero: midnight UTC on Redis, an arbitrary point (often boot time) with
the memory backend's monotonic clock. Each window has a counter; a request is admitted while the
counter plus its cost stays within ``rate.limit``.

Trade-offs:
    + The cheapest algorithm there is: one counter per key, trivial to reason about.
    - Allows bursts of up to ``2 * limit`` around a window boundary: ``limit``
      at the very end of one window plus ``limit`` at the start of the next.
      Use the sliding window or GCRA algorithms when that matters.
"""

from __future__ import annotations

import math

from throttlr.algorithms.base import Decision, State
from throttlr.rate import Rate

__all__ = ["FixedWindow"]


class FixedWindow:
    """Fixed window counter algorithm.

    State layout: ``(window_index, used)`` where ``window_index`` is
    ``floor(now / period)`` and ``used`` is the cost consumed in that window.
    Storing the *index* rather than the window start time keeps the equality
    check exact: it is a whole number, so float rounding cannot make two
    readings of the same window compare unequal.
    """

    __slots__ = ()

    name = "fixed_window"

    def evaluate(self, state: State | None, rate: Rate, cost: int, now: float) -> Decision:
        """Admit the request if the current window still has room for ``cost``."""
        window = float(math.floor(now / rate.period))
        # State from an earlier window is stale: the counter starts from zero.
        used = state[1] if state is not None and state[0] == window else 0.0

        # max() guards against float noise putting `now` a hair past the
        # computed window end, which would yield a tiny negative duration.
        reset_after = max(0.0, (window + 1) * rate.period - now)

        if used + cost <= rate.limit:
            used += cost
            return Decision(
                allowed=True,
                remaining=int(rate.limit - used),
                reset_after=reset_after,
                retry_after=0.0,
                state=(window, used),
                ttl=reset_after,
            )

        # Denied: since cost <= limit, the request will fit once the window
        # rolls over. A reservation that charged extra can push `used` past
        # the limit, hence the clamp.
        return Decision(
            allowed=False,
            remaining=max(0, int(rate.limit - used)),
            reset_after=reset_after,
            retry_after=reset_after,
            state=(window, used),
            ttl=reset_after,
        )

    def adjust(
        self, state: State | None, rate: Rate, delta: int, now: float, charged_at: float
    ) -> Decision:
        """Charge extra to the current window, or refund into the charged one.

        An extra charge goes to the window the work finished in, which may be
        a later one than the original charge: the cost is real either way.
        """
        window = float(math.floor(now / rate.period))
        used = state[1] if state is not None and state[0] == window else 0.0
        if delta >= 0:
            used += delta
        elif math.floor(charged_at / rate.period) == window:
            used = max(0.0, used + delta)
        # Otherwise: a refund for a window that is over. Nothing to give back.

        reset_after = max(0.0, (window + 1) * rate.period - now)
        return Decision(
            allowed=True,
            remaining=max(0, int(rate.limit - used)),
            reset_after=reset_after,
            retry_after=0.0,
            state=(window, used),
            ttl=reset_after,
        )

    def __repr__(self) -> str:
        return "FixedWindow()"
