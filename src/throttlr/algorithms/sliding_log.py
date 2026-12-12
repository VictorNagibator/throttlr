"""Sliding log.

Remembers when every admitted request happened (and what it cost), and admits
a new one while the cost logged in ``(now - period, now]`` plus its own stays
within ``rate.limit``. It is the only *exact* sliding limit here: no window
boundaries and no approximation.

Trade-offs:
    + Exact: no interval of one period ever sees more than ``limit``.
    - Memory and CPU grow with the limit: up to ``limit`` entries per key,
      scanned on every request. Use it for small limits where exactness
      matters (login attempts, password resets, expensive jobs), and
      :class:`SlidingWindow` or :class:`GCRA` for high-volume limits.

Requests logged at the same instant are merged into one entry, so a burst
does not cost more memory than a single request.
"""

from __future__ import annotations

from throttlr.algorithms.base import EPSILON, Decision, State
from throttlr.rate import Rate

__all__ = ["SlidingLog"]


class SlidingLog:
    """Sliding log algorithm.

    State layout: a flat ``(time_1, cost_1, time_2, cost_2, ...)`` of the
    logged requests still inside the window, oldest first. Flat rather than
    nested so it stays a plain :data:`~throttlr.algorithms.State`.
    """

    __slots__ = ()

    name = "sliding_log"

    def evaluate(self, state: State | None, rate: Rate, cost: int, now: float) -> Decision:
        """Admit the request if the cost logged in the last period leaves room for ``cost``."""
        limit, period = rate.limit, rate.period
        log = _live_entries(state, period, now)
        used = sum(logged_cost for _, logged_cost in log)

        if used + cost <= limit:
            if log and log[-1][0] == now:
                log[-1] = (now, log[-1][1] + cost)  # merge a same-instant burst
            else:
                log.append((now, cost))
            return Decision(
                allowed=True,
                remaining=int(limit - used - cost),
                # The entry just logged is the last to leave the window.
                reset_after=period,
                retry_after=0.0,
                state=tuple(value for entry in log for value in entry),
                ttl=period,
            )

        # Free the oldest entries until the request fits; it fits once the
        # last of them leaves the window. The loop terminates: denied means
        # the log is not empty, and since cost <= limit, freeing everything
        # always makes room.
        freed, index = used, 0
        while freed + cost > limit:
            freed -= log[index][1]
            index += 1
        retry_after = log[index - 1][0] + period - now

        reset_after = log[-1][0] + period - now
        return Decision(
            allowed=False,
            # A reservation that charged extra can push `used` past the limit.
            remaining=max(0, int(limit - used)),
            reset_after=max(0.0, reset_after),
            retry_after=max(0.0, retry_after),
            state=tuple(value for entry in log for value in entry),
            ttl=max(0.0, reset_after),
        )

    def adjust(
        self, state: State | None, rate: Rate, delta: int, now: float, charged_at: float
    ) -> Decision:
        """Log an extra charge now, or take a refund off the original entry.

        The original charge is the entry logged at ``charged_at`` (possibly
        merged with same-instant requests, which is fine: the refund is at
        most what this reservation put there). If it has already left the
        window, there is nothing to refund.
        """
        limit, period = rate.limit, rate.period
        log = _live_entries(state, period, now)
        if delta > 0:
            if log and log[-1][0] == now:
                log[-1] = (now, log[-1][1] + delta)
            else:
                log.append((now, delta))
        elif delta < 0:
            for i, (logged_at, logged_cost) in enumerate(log):
                if logged_at == charged_at:
                    left = max(0.0, logged_cost + delta)
                    if left > 0:
                        log[i] = (logged_at, left)
                    else:
                        del log[i]
                    break

        used = sum(logged_cost for _, logged_cost in log)
        reset_after = max(0.0, log[-1][0] + period - now) if log else 0.0
        return Decision(
            allowed=True,
            remaining=max(0, int(limit - used)),
            reset_after=reset_after,
            retry_after=0.0,
            state=tuple(value for entry in log for value in entry),
            ttl=reset_after,
        )

    def __repr__(self) -> str:
        return "SlidingLog()"


def _live_entries(state: State | None, period: float, now: float) -> list[tuple[float, float]]:
    """Unflatten the stored log, dropping entries that have left the window."""
    # An entry leaves exactly one period after it was logged; EPSILON keeps a
    # client that waited exactly `retry_after` from being denied over float noise.
    log: list[tuple[float, float]] = []
    if state is not None:
        for i in range(0, len(state), 2):
            logged_at, logged_cost = state[i], state[i + 1]
            if now - logged_at + EPSILON < period:
                log.append((logged_at, logged_cost))
    return log
