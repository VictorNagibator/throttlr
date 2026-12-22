"""Reservations: limit by a cost that is only known after the work is done.

The canonical case is an LLM call: it should count against a tokens-per-minute
limit, but the token count is only in the response. Charging afterwards lets a
burst of concurrent calls overshoot the limit, and charging only an estimate
drifts from reality. A reservation does both: it charges the estimate up
front, so concurrent requests see it at once, and corrects it later::

    async with limiter.reserve("team:7", "200000/minute", cost=4_000) as reservation:
        response = await llm.complete(prompt)
        await reservation.commit(response.usage.total_tokens)

A reservation that is never committed keeps its estimate: if the handler
crashed halfway, the work may well have happened, so this is the safe default.
Call :meth:`Reservation.cancel` when it is known that nothing was consumed.

With a limiter in shadow mode, ``async with`` never raises: a would-be denial
runs the body anyway, charges nothing (as enforcement would), and its
``commit`` is a no-op. So is the ``commit`` of a reservation admitted by the
``on_backend_error="allow"`` failure policy: it charged nothing either.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Generator, Sequence
from types import TracebackType
from typing import Any

from throttlr.algorithms.base import Algorithm
from throttlr.backends.base import Backend, Check
from throttlr.breaker import CircuitBreaker
from throttlr.deny_cache import DenyCache
from throttlr.exceptions import BackendError, RateLimitExceeded
from throttlr.hooks import Hook, LimitEvent, emit
from throttlr.result import RateLimitResult

__all__ = ["PendingReservation", "Reservation"]


class Reservation:
    """An admitted (or denied) charge of an estimated cost, open for correction.

    Created by :meth:`throttlr.Limiter.reserve`; not meant to be built directly.

    Attributes:
        estimate: The cost charged up front.
        result: The decision on the estimate. If it was denied, nothing was
            charged and there is nothing to commit (in shadow mode, ``commit``
            and ``cancel`` are then accepted and do nothing). If it is
            ``degraded`` and allowed, nothing was charged either, and
            ``commit`` and ``cancel`` do nothing.
    """

    __slots__ = (
        "_algorithm",
        "_backend",
        "_breaker",
        "_charged_at",
        "_checks",
        "_combine",
        "_committing",
        "_deny_cache",
        "_hooks",
        "_key",
        "_settled",
        "estimate",
        "result",
    )

    def __init__(
        self,
        *,
        backend: Backend,
        algorithm: Algorithm,
        breaker: CircuitBreaker,
        checks: Sequence[Check],
        estimate: int,
        result: RateLimitResult,
        charged_at: float,
        combine: Callable[[Sequence[RateLimitResult]], RateLimitResult],
        hooks: Sequence[Hook] = (),
        key: str = "",
        deny_cache: DenyCache | None = None,
    ) -> None:
        self._backend = backend
        self._algorithm = algorithm
        self._breaker = breaker
        self._checks = tuple(checks)
        self._charged_at = charged_at
        self._combine = combine
        self._hooks = tuple(hooks)
        self._key = key
        self._deny_cache = deny_cache
        # A denied or degraded reservation charged nothing: it starts out settled.
        self._settled = not result.allowed or result.degraded
        # True while a commit awaits the backend, see commit().
        self._committing = False
        self.estimate = estimate
        self.result = result

    @property
    def allowed(self) -> bool:
        """Whether the estimate was admitted (and charged)."""
        return self.result.allowed

    @property
    def settled(self) -> bool:
        """Whether the reservation can no longer be committed or cancelled."""
        return self._settled

    async def commit(self, actual: int) -> RateLimitResult:
        """Replace the estimate with the actual cost.

        The difference is applied to every rate of the reservation, atomically:
        a smaller actual cost is refunded, a larger one is charged on top.
        The extra charge is never refused (the work is done), so it may push
        the quota into debt and make later requests wait longer.

        Args:
            actual: The real cost, ``0`` or more. It may exceed the limit.

        Returns:
            The quota after the correction (``allowed`` is always ``True``),
            or :attr:`result` unchanged if nothing was charged (a would-be
            denial in shadow mode, or a reservation admitted by the
            ``"allow"`` failure policy).

        Raises:
            TypeError: If ``actual`` is not an int.
            ValueError: If ``actual`` is negative.
            RuntimeError: If the reservation was denied (outside shadow mode),
                already committed or cancelled, or another ``commit`` or
                ``cancel`` of it is still in progress.
            BackendError: If the storage fails, whatever the failure policy
                (it decides admissions, and a commit is not one). The
                reservation stays open, so the commit can be retried. If only
                the reply was lost (a timeout), the correction was applied and
                a retry applies it again: see the reservations guide.
        """
        if isinstance(actual, bool) or not isinstance(actual, int):
            raise TypeError(f"actual must be an int, got {type(actual).__name__}")
        if actual < 0:
            raise ValueError(f"actual must be >= 0, got {actual}")
        if not self.result.allowed:
            if self.result.shadow:
                # Shadow mode let the work run although enforcement would not
                # have. Charging it now would make the counters diverge from
                # the enforced world they simulate, so the commit does nothing.
                self._report(actual, self.result, None, 0.0)
                return self.result
            raise RuntimeError("the reservation was denied: nothing was charged, nothing to commit")
        if self.result.degraded:
            # Admitted while the backend was down: nothing to correct.
            self._report(actual, self.result, None, 0.0)
            return self.result
        if self._settled:
            raise RuntimeError("the reservation is already settled")
        if self._committing:
            # Two corrections in flight would both apply: two cancel() calls
            # would refund the estimate twice, handing out capacity that
            # other requests already paid for.
            raise RuntimeError("a commit or cancel of this reservation is already in progress")

        self._committing = True
        start = time.perf_counter()
        try:
            outcome = await self._breaker.call(
                lambda: self._backend.adjust(
                    self._algorithm, self._checks, actual - self.estimate, self._charged_at
                )
            )
        except BackendError as exc:
            self._report(actual, None, exc, time.perf_counter() - start)
            raise
        finally:
            self._committing = False
        # Only after the backend succeeded: a failed commit can be retried.
        self._settled = True
        if self._deny_cache is not None:
            # A refund may have freed capacity before a cached retry_after.
            self._deny_cache.forget(self._checks)
        result = self._combine(outcome.results)
        self._report(actual, result, None, time.perf_counter() - start)
        return result

    async def cancel(self) -> RateLimitResult:
        """Refund the whole estimate: nothing was consumed after all.

        Same as ``commit(0)``; see :meth:`commit` for the errors.
        """
        return await self.commit(0)

    def _report(
        self,
        actual: int,
        result: RateLimitResult | None,
        error: BackendError | None,
        duration: float,
    ) -> None:
        """Send the ``commit`` event to the hooks, if there are any."""
        if self._hooks:
            emit(
                self._hooks,
                LimitEvent(
                    operation="commit",
                    key=self._key,
                    rates=tuple(check.rate for check in self._checks),
                    cost=actual,
                    result=result,
                    error=error,
                    duration=duration,
                ),
            )

    def __repr__(self) -> str:
        if not self.result.allowed:
            return f"<Reservation estimate={self.estimate} denied>"
        if self.result.degraded:
            return f"<Reservation estimate={self.estimate} degraded>"
        status = "settled" if self._settled else "open"
        return f"<Reservation estimate={self.estimate} {status}>"


class PendingReservation:
    """What :meth:`throttlr.Limiter.reserve` returns: await it, or use it as ``async with``.

    * ``reservation = await limiter.reserve(...)`` gives a :class:`Reservation`
      that may be denied: check ``reservation.allowed``.
    * ``async with limiter.reserve(...) as reservation:`` raises
      :class:`~throttlr.RateLimitExceeded` on denial, so the body only runs
      with the estimate charged (in shadow mode it always runs). Leaving the
      block without committing keeps the estimate.
    """

    __slots__ = ("_make",)

    def __init__(self, make: Callable[[], Awaitable[Reservation]]) -> None:
        # A factory rather than a coroutine: an unawaited coroutine object
        # would trigger "coroutine was never awaited" warnings.
        self._make = make

    def __await__(self) -> Generator[Any, None, Reservation]:
        return self._make().__await__()

    async def __aenter__(self) -> Reservation:
        reservation = await self._make()
        if not reservation.allowed and not reservation.result.shadow:
            raise RateLimitExceeded(reservation.result)
        return reservation

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        # Nothing to do: an uncommitted reservation keeps its estimate, which
        # is already charged. Exceptions propagate.
        return None
