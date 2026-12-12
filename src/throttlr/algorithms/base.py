"""The contract every rate limiting algorithm implements.

An algorithm is a *pure state transition*: given the stored state, a rate, the
cost of the request and the current time, it returns a :class:`Decision` that
contains both the verdict and the state to store if the request is accepted.

Keeping algorithms pure (no I/O, no clock, no locks) is what makes the design
work:

* backends decide *how* to apply a transition atomically (a lock in memory,
  a Lua script in Redis) without knowing *what* the algorithm does;
* the pure-Python implementation doubles as the reference the Redis scripts
  are tested against;
* algorithms are trivially unit- and property-testable.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, TypeAlias, runtime_checkable

from throttlr.rate import Rate
from throttlr.result import RateLimitResult

__all__ = ["EPSILON", "Algorithm", "Decision", "State"]

#: Stored algorithm state: a short tuple of floats.
#:
#: Deliberately not a per-algorithm class: a flat tuple of numbers maps 1:1
#: onto a Redis hash / list, is cheap to copy and keeps the backend protocol
#: free of generics. Each algorithm documents the meaning of its fields.
State: TypeAlias = tuple[float, ...]

#: Tolerance for float comparisons. Token arithmetic accumulates rounding
#: noise (e.g. 3 refills of 0.1 tokens give 0.30000000000000004), and without
#: a tolerance a client could be denied while holding "2.9999999999" of the
#: 3 tokens it needs.
EPSILON = 1e-9


@dataclass(frozen=True, slots=True)
class Decision:
    """The result of evaluating one rate for one request.

    Attributes:
        allowed: Whether this rate admits the request.
        remaining: Whole units of cost left after the request (if admitted)
            or right now (if denied).
        reset_after: Seconds until this rate is fully replenished.
        retry_after: Seconds until a request of the same cost would be
            admitted. ``0.0`` when ``allowed``.
        state: State to store *if* the request is committed. Backends must
            discard it when the request (or any other rate of a compound
            limit) is denied.
        ttl: Seconds after which ``state`` is indistinguishable from "no
            state". Backends use it as the key expiry, so idle clients cost
            no memory.
    """

    allowed: bool
    remaining: int
    reset_after: float
    retry_after: float
    state: State
    ttl: float

    def to_result(self, rate: Rate) -> RateLimitResult:
        """Convert to the public result type for the given rate."""
        return RateLimitResult(
            allowed=self.allowed,
            limit=rate.limit,
            remaining=self.remaining,
            reset_after=self.reset_after,
            retry_after=self.retry_after,
            rate=rate,
        )


@runtime_checkable
class Algorithm(Protocol):
    """A rate limiting algorithm.

    Implementations must be stateless (all state lives in :data:`State`) and
    deterministic: the same inputs always produce the same decision.
    """

    #: Stable identifier, part of storage keys and used by distributed
    #: backends to pick the matching server-side script. Changing it for an
    #: existing algorithm orphans all stored state.
    name: str

    def evaluate(self, state: State | None, rate: Rate, cost: int, now: float) -> Decision:
        """Decide on a request.

        Args:
            state: Previously stored state, or ``None`` if there is none
                (first request, or the state expired).
            rate: The rate to enforce.
            cost: Units of cost the request consumes. ``1 <= cost <= rate.limit``
                is guaranteed by the caller.
            now: Current time in seconds, from the backend's clock.

        Returns:
            The decision, including the state to store on commit.
        """
        ...

    def adjust(
        self, state: State | None, rate: Rate, delta: int, now: float, charged_at: float
    ) -> Decision:
        """Correct an earlier charge by ``delta``, unconditionally.

        Used by reservations once the real cost is known:

        * ``delta > 0`` charges extra. The work has already happened, so it
          cannot be refused: the quota may go into debt, and later requests
          wait until it is paid off.
        * ``delta < 0`` refunds. A refund never raises the quota above full,
          and for windowed algorithms it only goes back into the window the
          cost was charged to; a refund for a window that is over is dropped,
          because giving it to a later window would let that window overshoot.

        Args:
            state: Currently stored state, or ``None``.
            rate: The rate the original charge was made against.
            delta: Signed cost correction.
            now: Current time, from the backend's clock.
            charged_at: Backend time of the original charge.

        Returns:
            A decision with ``allowed=True`` that describes the quota after
            the adjustment. Backends store its state unconditionally.
        """
        ...
