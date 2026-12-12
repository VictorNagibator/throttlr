"""Token bucket.

A bucket holds up to ``rate.limit`` tokens and is refilled continuously at
``rate.limit / rate.period`` tokens per second. A request takes ``cost``
tokens; if there are not enough, it is denied and takes nothing.

Trade-offs:
    + Smooth: there are no window boundaries to game.
    + Allows controlled bursts: an idle client can spend a full bucket at
      once, then is held to the steady refill rate.
    - Two numbers of state per key instead of one (see GCRA for a
      single-number equivalent).

The refill is computed lazily on each request from the elapsed time, so
nothing has to run in the background.
"""

from __future__ import annotations

import math

from throttlr.algorithms.base import EPSILON, Decision, State
from throttlr.rate import Rate

__all__ = ["TokenBucket"]


class TokenBucket:
    """Token bucket algorithm with capacity ``rate.limit``.

    State layout: ``(tokens, updated_at)``: the token count right after the
    last committed request and the time of that request. A missing state means
    a full bucket.
    """

    __slots__ = ()

    name = "token_bucket"

    def evaluate(self, state: State | None, rate: Rate, cost: int, now: float) -> Decision:
        """Admit the request if the (lazily refilled) bucket holds ``cost`` tokens."""
        capacity = float(rate.limit)
        interval = rate.emission_interval  # seconds needed to refill one token

        if state is None:
            tokens = capacity
        else:
            stored, updated_at = state
            # A clock that went backwards (should not happen with monotonic
            # time) must not *drain* the bucket: treat it as zero elapsed time.
            elapsed = max(0.0, now - updated_at)
            tokens = min(capacity, stored + elapsed / interval)

        if tokens + EPSILON >= cost:
            # Clamp: EPSILON may let tokens dip to -1e-10, which is really zero.
            left = max(0.0, tokens - cost)
            reset_after = (capacity - left) * interval
            return Decision(
                allowed=True,
                remaining=math.floor(left + EPSILON),
                reset_after=reset_after,
                retry_after=0.0,
                state=(left, now),
                # Once the bucket is full again the state carries no
                # information, so it can safely expire.
                ttl=reset_after,
            )

        reset_after = (capacity - tokens) * interval
        return Decision(
            allowed=False,
            remaining=math.floor(tokens + EPSILON),
            reset_after=reset_after,
            # Time for the missing tokens to drip in.
            retry_after=(cost - tokens) * interval,
            state=(tokens, now),
            ttl=reset_after,
        )

    def __repr__(self) -> str:
        return "TokenBucket()"
