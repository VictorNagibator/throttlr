"""Hooks: observe every decision of a limiter, for metrics and tracing.

A hook is any callable that takes a :class:`LimitEvent`. The limiter calls its
hooks after each operation that reached a decision or failed: ``hit``
(including ``enforce``, the decorator and the HTTP integrations), ``reserve``
and a reservation's ``commit`` or ``cancel``::

    def count(event: LimitEvent) -> None:
        if event.result is not None and not event.result.allowed:
            denials[event.limit] += 1

    limiter = Limiter(hooks=[count])

Ready-made hooks export metrics to Prometheus
(:mod:`throttlr.integrations.prometheus`) and OpenTelemetry
(:mod:`throttlr.integrations.opentelemetry`).

Hooks are synchronous and run inline, on the request path: keep them cheap
(increment a counter, record a value) and hand anything slow to a queue. An
exception raised by a hook is logged to the ``throttlr.hooks`` logger and
otherwise ignored: observing a limit must never break it.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal, TypeAlias

from throttlr.exceptions import BackendError
from throttlr.rate import Rate
from throttlr.result import RateLimitResult

__all__ = ["Hook", "LimitEvent", "Operation"]

#: Exceptions raised by hooks are logged here, with the traceback.
hooks_logger = logging.getLogger("throttlr.hooks")

#: What the limiter did: decide on a request (``"hit"``), reserve an estimate
#: (``"reserve"``) or correct a reservation (``"commit"``, also for ``cancel``).
Operation: TypeAlias = Literal["hit", "reserve", "commit"]


@dataclass(frozen=True, slots=True, kw_only=True)
class LimitEvent:
    """One operation of a limiter, as reported to its hooks.

    Attributes:
        operation: What the limiter did, see :data:`Operation`.
        key: The key passed by the caller (not the storage key). It identifies
            a client, so it is unbounded: never use it as a metric label.
        rates: Every rate of the operation.
        cost: The cost charged: the request's cost for ``"hit"``, the estimate
            for ``"reserve"``, the actual cost for ``"commit"``.
        result: The decision, or ``None`` if the operation failed with
            ``error`` and nothing decided (failure policy ``"raise"``, or a
            failed commit). For ``"commit"`` it describes the quota after the
            correction.
        error: The backend failure, if there was one. With the ``"allow"`` or
            ``"deny"`` failure policy, ``result`` is then the policy's
            decision (``degraded=True``). A :class:`~throttlr.CircuitOpenError`
            means the backend was not called at all.
        duration: Seconds spent in the backend, including a failed attempt.
            ``0.0`` when the backend was not called: an open circuit, a
            denial from the deny-cache, or a commit with nothing to correct.
        cached: True if the decision is a denial repeated by the limiter's
            :class:`~throttlr.DenyCache` without asking the backend.
    """

    operation: Operation
    key: str
    rates: tuple[Rate, ...]
    cost: int
    result: RateLimitResult | None
    error: BackendError | None = None
    duration: float = 0.0
    cached: bool = False

    @property
    def limit(self) -> str:
        """The rates as one bounded label, e.g. ``"10/s; 1000/d"``.

        It names the configured policy rather than the client, so it is safe
        as a metric label.
        """
        return "; ".join(str(rate) for rate in self.rates)

    @property
    def outcome(self) -> Literal["allowed", "denied", "error"]:
        """How the operation ended, a bounded label.

        ``"allowed"`` or ``"denied"`` (the real verdict, also in shadow mode),
        or ``"error"`` if it failed without a decision (``result`` is ``None``).
        """
        if self.result is None:
            return "error"
        return "allowed" if self.result.allowed else "denied"


#: A callable that observes a :class:`LimitEvent`.
Hook: TypeAlias = Callable[[LimitEvent], None]


def emit(hooks: Sequence[Hook], event: LimitEvent) -> None:
    """Call every hook with ``event``, logging and swallowing their exceptions."""
    for hook in hooks:
        try:
            hook(event)
        except Exception:  # noqa: PERF203 - one failing hook must not silence the others
            hooks_logger.exception("hook %r failed on %s event", hook, event.operation)
