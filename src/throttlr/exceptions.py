"""Exception hierarchy.

Every exception raised by throttlr derives from :class:`ThrottlrError`, so
callers can catch everything coming from the library with a single ``except``
clause while still being able to handle specific failures precisely.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from throttlr.result import RateLimitResult

__all__ = [
    "BackendError",
    "CircuitOpenError",
    "RateLimitExceeded",
    "RateParseError",
    "ThrottlrError",
]


class ThrottlrError(Exception):
    """Base class for all errors raised by throttlr."""


class RateParseError(ThrottlrError, ValueError):
    """A rate string such as ``"10/minute"`` could not be parsed.

    Also a :class:`ValueError`, because that is what a caller passing a bad
    literal would naturally expect to catch.
    """


class BackendError(ThrottlrError):
    """The storage backend (e.g. Redis) failed or is unreachable.

    The limiter's failure policy (fail-open / fail-closed) decides whether this
    error propagates to the caller or is turned into an allow/deny decision.
    """


class CircuitOpenError(BackendError):
    """The circuit breaker is open: the backend was not called at all.

    A :class:`BackendError`, so the failure policy and existing ``except
    BackendError`` clauses treat it like the outage it stands for.

    Attributes:
        retry_after: Seconds until the breaker probes the backend again.
    """

    def __init__(self, retry_after: float) -> None:
        self.retry_after = retry_after
        super().__init__(f"circuit open: backend not called, next probe in {retry_after:.3f}s")


class RateLimitExceeded(ThrottlrError):
    """Raised by the enforcing APIs (decorators, ``limiter.enforce``) on denial.

    Attributes:
        result: The decision that caused the denial. Carries ``retry_after``
            so handlers can build a proper ``429`` response.
    """

    def __init__(self, result: RateLimitResult) -> None:
        self.result = result
        super().__init__(f"rate limit exceeded, retry after {result.retry_after:.3f}s")
