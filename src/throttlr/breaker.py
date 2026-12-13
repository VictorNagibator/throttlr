"""A circuit breaker that stops calling a backend that keeps failing.

When Redis is down, every request that still tries it waits for a connection
timeout, piles up, and adds load to a server that is trying to come back. The
breaker counts consecutive :class:`~throttlr.BackendError` failures; once there
are ``failure_threshold`` of them the circuit *opens* and calls fail at once
with :class:`~throttlr.CircuitOpenError`, without touching the backend. After
``recovery_timeout`` seconds one call is let through as a *probe*: its success
closes the circuit, its failure opens it for another cooldown. ::

    closed --(threshold failures)--> open --(cooldown)--> half-open (one probe)
      ^                                ^                        |
      +----------- probe succeeded ----+---- probe failed ------+

The state lives in the process: each process judges for itself whether it can
reach the backend. Limiters that share a backend should share a breaker.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Literal, TypeAlias, TypeVar

from throttlr.clock import Clock, MonotonicClock
from throttlr.exceptions import BackendError, CircuitOpenError

__all__ = ["BreakerState", "CircuitBreaker"]

#: Backend failures absorbed by a failure policy and breaker transitions are
#: logged here. A dedicated logger, so it can be routed or silenced on its own.
failure_logger = logging.getLogger("throttlr.failure")

#: ``"half_open"`` only while a probe is in flight.
BreakerState: TypeAlias = Literal["closed", "open", "half_open"]

T = TypeVar("T")


class CircuitBreaker:
    """Fails fast while a backend is down and probes it periodically.

    Args:
        failure_threshold: Consecutive backend failures that open the circuit.
        recovery_timeout: Seconds the circuit stays open before a probe.
        clock: Time source; inject a :class:`~throttlr.ManualClock` in tests.

    Only :class:`~throttlr.BackendError` counts as a failure. Other exceptions
    (a bug, a cancellation) neither count nor reset the count.

    Example:
        >>> from throttlr import Limiter, MemoryBackend
        >>> breaker = CircuitBreaker(failure_threshold=3, recovery_timeout=5.0)
        >>> backend = MemoryBackend()
        >>> api = Limiter(backend, breaker=breaker, on_backend_error="allow")
        >>> login = Limiter(backend, breaker=breaker, on_backend_error="deny")
    """

    __slots__ = (
        "_clock",
        "_failure_threshold",
        "_failures",
        "_opened_at",
        "_probing",
        "_recovery_timeout",
    )

    def __init__(
        self,
        *,
        failure_threshold: int = 5,
        recovery_timeout: float = 10.0,
        clock: Clock | None = None,
    ) -> None:
        if isinstance(failure_threshold, bool) or not isinstance(failure_threshold, int):
            raise TypeError(f"failure_threshold must be an int, got {failure_threshold!r}")
        if failure_threshold < 1:
            raise ValueError(f"failure_threshold must be >= 1, got {failure_threshold}")
        if not recovery_timeout > 0:
            raise ValueError(f"recovery_timeout must be > 0, got {recovery_timeout!r}")
        self._failure_threshold = failure_threshold
        self._recovery_timeout = float(recovery_timeout)
        self._clock: Clock = clock if clock is not None else MonotonicClock()
        self._failures = 0
        self._opened_at: float | None = None
        self._probing = False

    @property
    def failure_threshold(self) -> int:
        """Consecutive backend failures that open the circuit."""
        return self._failure_threshold

    @property
    def recovery_timeout(self) -> float:
        """Seconds the circuit stays open before a probe."""
        return self._recovery_timeout

    @property
    def state(self) -> BreakerState:
        """``"closed"``, ``"open"``, or ``"half_open"`` while a probe is in flight.

        An open circuit whose cooldown is over still reads ``"open"``: the
        next call becomes the probe.
        """
        if self._opened_at is None:
            return "closed"
        return "half_open" if self._probing else "open"

    @property
    def retry_after(self) -> float:
        """Seconds until the backend is probed again.

        The rest of the cooldown while the circuit is open, otherwise a full
        cooldown: a failure is fresh and no probe is scheduled yet.
        """
        if self._opened_at is not None:
            left = self._opened_at + self._recovery_timeout - self._clock.now()
            if left > 0:
                return left
        return self._recovery_timeout

    async def call(self, operation: Callable[[], Awaitable[T]]) -> T:
        """Run ``operation`` unless the circuit is open, and record how it went.

        Args:
            operation: A zero-argument callable returning an awaitable (a
                factory, so a short-circuited call creates no coroutine).

        Returns:
            Whatever ``operation`` returns.

        Raises:
            CircuitOpenError: Without calling ``operation``, while the circuit
                is open or another call is probing.
            BackendError: If ``operation`` raises it (it is recorded first).
        """
        probe = self._admit()
        try:
            value = await operation()
        except BackendError as exc:
            self._record_failure(exc, probe=probe)
            raise
        except BaseException:
            # Not a verdict on the backend: let the next call probe instead.
            if probe:
                self._probing = False
            raise
        self._record_success(probe=probe)
        return value

    def reset(self) -> None:
        """Close the circuit and forget past failures."""
        self._failures = 0
        self._opened_at = None
        self._probing = False

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------
    def _admit(self) -> bool:
        """Raise if the call must not run; return whether it is the probe."""
        if self._opened_at is None:
            return False
        if self._probing or self._clock.now() < self._opened_at + self._recovery_timeout:
            raise CircuitOpenError(self.retry_after)
        self._probing = True
        failure_logger.info("circuit half-open: probing the backend")
        return True

    def _record_failure(self, exc: BackendError, *, probe: bool) -> None:
        if probe:
            self._probing = False
            self._opened_at = self._clock.now()
            failure_logger.warning(
                "circuit reopened for %.3gs: probe failed: %s", self._recovery_timeout, exc
            )
        elif self._opened_at is None:
            self._failures += 1
            if self._failures >= self._failure_threshold:
                self._opened_at = self._clock.now()
                failure_logger.warning(
                    "circuit opened for %.3gs after %d consecutive backend failures: %s",
                    self._recovery_timeout,
                    self._failures,
                    exc,
                )
        # Otherwise the call started before the circuit opened: already counted.

    def _record_success(self, *, probe: bool) -> None:
        if probe:
            self._opened_at = None
            self._probing = False
            failure_logger.info("circuit closed: the backend answered the probe")
        if self._opened_at is None:
            self._failures = 0

    def __repr__(self) -> str:
        return (
            f"CircuitBreaker(state={self.state!r}, failure_threshold={self._failure_threshold}, "
            f"recovery_timeout={self._recovery_timeout!r})"
        )
