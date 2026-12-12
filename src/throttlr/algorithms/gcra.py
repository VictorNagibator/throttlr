"""Generic Cell Rate Algorithm (GCRA).

GCRA comes from ATM networks and is the algorithm behind ``redis-cell`` and
many API gateways. Instead of counting tokens it stores a single timestamp,
the *theoretical arrival time* (TAT): the moment at which the client's past
traffic will have been "paid off" at the steady rate. Each request pushes the
TAT forward by ``cost`` emission intervals, and a request is admitted while
the TAT stays at most one ``period`` ahead of now.

Trade-offs:
    + One number of state per key: the cheapest smooth algorithm.
    + Same behaviour as a token bucket of capacity ``rate.limit``: bursts of up
      to ``limit``, then the steady rate. A property test checks the two agree.
    - The state is an absolute time, so its float precision depends on how big
      clock readings are. Monotonic clocks are small; the Redis backend counts
      server time from a 2025 epoch for the same reason.

Decisions are made in token units, exactly like :class:`TokenBucket`: the
"debt" ``tat - now`` converts to tokens already spent, and the same
:data:`EPSILON` tolerance absorbs float noise. That is what makes the two
algorithms interchangeable, down to ``remaining`` and ``retry_after``.
"""

from __future__ import annotations

import math

from throttlr.algorithms.base import EPSILON, Decision, State
from throttlr.rate import Rate

__all__ = ["GCRA"]


class GCRA:
    """GCRA with a burst tolerance of ``rate.limit`` requests.

    State layout: ``(tat,)``: the theoretical arrival time after the last
    committed request. A missing state, or a TAT in the past, means the client
    owes nothing and can burst ``rate.limit``.
    """

    __slots__ = ()

    name = "gcra"

    def evaluate(self, state: State | None, rate: Rate, cost: int, now: float) -> Decision:
        """Admit the request if pushing the TAT by ``cost`` keeps it within one period."""
        interval = rate.emission_interval  # seconds of debt one unit of cost adds

        # A TAT in the past is no debt at all: idle time is not banked beyond
        # a full burst.
        tat = now if state is None else max(state[0], now)
        debt = tat - now
        tokens = rate.limit - debt / interval

        if tokens + EPSILON >= cost:
            new_tat = tat + cost * interval
            # Clamp: EPSILON may let tokens dip to -1e-10, which is really zero.
            left = max(0.0, tokens - cost)
            # Fully replenished once the TAT is reached. max() guards against
            # float noise in the subtraction of two large times.
            reset_after = max(0.0, new_tat - now)
            return Decision(
                allowed=True,
                remaining=math.floor(left + EPSILON),
                reset_after=reset_after,
                retry_after=0.0,
                state=(new_tat,),
                # A TAT in the past carries no information, so the state can
                # expire exactly when it is reached.
                ttl=reset_after,
            )

        return Decision(
            allowed=False,
            # A reservation that charged extra can push the TAT more than one
            # period ahead, i.e. into debt.
            remaining=max(0, math.floor(tokens + EPSILON)),
            reset_after=debt,
            # Time for the debt to shrink until `cost` fits: the same formula
            # as a token bucket waiting for its missing tokens.
            retry_after=(cost - tokens) * interval,
            state=(tat,),
            ttl=debt,
        )

    def adjust(
        self, state: State | None, rate: Rate, delta: int, now: float, charged_at: float
    ) -> Decision:
        """Move the TAT by ``delta`` emission intervals, never into the past.

        The token bucket's adjustment in GCRA terms: a refund is capped at
        "no debt" (TAT = now) like tokens are capped at capacity, and an extra
        charge may push the TAT beyond one period ahead (debt).
        """
        interval = rate.emission_interval
        tat = now if state is None else max(state[0], now)
        new_tat = max(now, tat + delta * interval)
        debt = new_tat - now
        tokens = rate.limit - debt / interval
        return Decision(
            allowed=True,
            remaining=max(0, math.floor(tokens + EPSILON)),
            reset_after=debt,
            retry_after=0.0,
            state=(new_tat,),
            ttl=debt,
        )

    def __repr__(self) -> str:
        return "GCRA()"
