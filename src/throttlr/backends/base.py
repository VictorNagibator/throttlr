"""The contract every storage backend implements."""

from __future__ import annotations

from collections.abc import Sequence
from typing import NamedTuple, Protocol, runtime_checkable

from throttlr.algorithms.base import Algorithm
from throttlr.rate import Rate
from throttlr.result import RateLimitResult

__all__ = ["Backend", "Check", "Outcome"]


class Check(NamedTuple):
    """One rate to evaluate, together with the storage key that holds its state."""

    key: str
    rate: Rate


class Outcome(NamedTuple):
    """What a backend reports after applying a transition."""

    #: One result per check, in the order of the checks.
    results: list[RateLimitResult]
    #: The backend time the transition was evaluated at. Opaque to callers
    #: (the Redis backend counts server time from its own epoch) but stable
    #: within one backend: reservations hand it back later so that a refund
    #: lands in the window the cost was charged to.
    now: float


@runtime_checkable
class Backend(Protocol):
    """Stores algorithm state and applies algorithm transitions atomically.

    The main operation, :meth:`apply`, is where the library's main guarantee
    lives: **all-or-nothing** evaluation of several rates. Implementations must
    ensure that

    1. no other ``apply`` touching the same keys interleaves with this one
       (no check-then-act races), and
    2. state is written for *every* check if *all* of them admit the request,
       and for *none* of them otherwise.
    """

    async def apply(
        self,
        algorithm: Algorithm,
        checks: Sequence[Check],
        cost: int,
    ) -> Outcome:
        """Evaluate all checks atomically and commit only if all admit the request.

        Args:
            algorithm: The algorithm that defines the state transition.
            checks: Rates with their storage keys. Keys are unique.
            cost: Cost of the request, already validated by the caller.

        Returns:
            One result per check, in the same order, and the evaluation time.

        Raises:
            BackendError: If the underlying storage fails.
        """
        ...

    async def adjust(
        self,
        algorithm: Algorithm,
        checks: Sequence[Check],
        delta: int,
        charged_at: float,
    ) -> Outcome:
        """Correct an earlier charge on every check atomically (see ``Algorithm.adjust``).

        Unlike :meth:`apply`, this always commits: corrections describe cost
        that has already been incurred (or refunded) and cannot be refused.

        Args:
            algorithm: The algorithm the original charge was made with.
            checks: The checks of the original charge.
            delta: Signed cost correction.
            charged_at: ``Outcome.now`` of the original charge.

        Returns:
            One result per check describing the quota after the correction,
            and the evaluation time.

        Raises:
            BackendError: If the underlying storage fails.
        """
        ...

    async def clear(self) -> None:
        """Drop all state owned by this backend (handy in tests and admin tools)."""
        ...
