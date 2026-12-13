"""The outcome of a rate limit check."""

from __future__ import annotations

from dataclasses import dataclass

from throttlr.rate import Rate

__all__ = ["RateLimitResult"]


@dataclass(frozen=True, slots=True, kw_only=True)
class RateLimitResult:
    """Immutable decision returned by every limiter call.

    The field set deliberately mirrors the IETF ``RateLimit`` header draft
    (limit / remaining / reset), so turning a result into HTTP headers is a
    direct mapping with no extra bookkeeping.

    Attributes:
        allowed: Whether the request may proceed.
        limit: Capacity of the (most restrictive) rate that was checked.
        remaining: Units of cost still available right now. Never negative.
        reset_after: Seconds until the limit is fully replenished.
        retry_after: Seconds until a request of the same cost would be allowed.
            Always ``0.0`` when ``allowed`` is true.
        shadow: True if the limiter runs in shadow mode. ``allowed`` is then
            the *would-be* decision and the request was let through anyway:
            useful for measuring the impact of a new limit before enforcing it.
        degraded: True if the backend failed and the limiter's failure policy
            (``on_backend_error="allow"`` or ``"deny"``) decided instead. The
            quota is then unknown: ``remaining`` and ``reset_after`` are ``0``.
        rate: The rate this result describes. For a compound limit it is the
            *binding* rate (the one that denied the request, or the one
            closest to running out), which is what HTTP headers report.
            ``None`` only for results built by hand.
    """

    allowed: bool
    limit: int
    remaining: int
    reset_after: float
    retry_after: float = 0.0
    shadow: bool = False
    degraded: bool = False
    rate: Rate | None = None

    def __post_init__(self) -> None:
        # Validate invariants early: a broken result produced by a buggy
        # backend should fail loudly here, not as a weird HTTP header later.
        if self.remaining < 0:
            raise ValueError(f"remaining must be >= 0, got {self.remaining}")
        if self.reset_after < 0 or self.retry_after < 0:
            raise ValueError("reset_after and retry_after must be >= 0")
        if self.allowed and self.retry_after != 0:
            raise ValueError("an allowed result cannot have a positive retry_after")
