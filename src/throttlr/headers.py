"""HTTP response headers for rate limit results, framework-agnostic.

Two styles are supported:

``"ietf"`` (default)
    The IETF HTTPAPI working group draft *RateLimit header fields for HTTP*
    (draft-ietf-httpapi-ratelimit-headers). Policies are named, so compound
    limits can be described precisely::

        RateLimit-Policy: "10/s";q=10;w=1, "1000/d";q=1000;w=86400
        RateLimit: "10/s";r=7;t=1

    ``RateLimit-Policy`` lists every quota that applies; ``RateLimit`` reports
    the remaining units (``r``) and seconds to reset (``t``) of the *binding*
    policy, the one the client should pay attention to.

``"legacy"``
    The de facto ``X-RateLimit-*`` trio used by many public APIs::

        X-RateLimit-Limit: 10
        X-RateLimit-Remaining: 7
        X-RateLimit-Reset: 1

Denied requests additionally get ``Retry-After`` (RFC 9110), in whole seconds.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Literal, TypeAlias

from throttlr.rate import Rate
from throttlr.result import RateLimitResult

__all__ = ["HeaderStyle", "rate_limit_headers", "validate_style"]

#: Which header set to emit; ``None`` emits nothing but ``Retry-After``.
HeaderStyle: TypeAlias = Literal["ietf", "legacy"] | None


def rate_limit_headers(
    result: RateLimitResult,
    rates: Sequence[Rate] = (),
    style: HeaderStyle = "ietf",
) -> dict[str, str]:
    """Build the response headers for a rate limit decision.

    Args:
        result: The decision returned by the limiter.
        rates: All rates that were checked, used for ``RateLimit-Policy``.
            Defaults to just the binding rate of ``result``.
        style: ``"ietf"``, ``"legacy"`` or ``None`` (see the module docstring).

    Returns:
        Header names mapped to values, ready to merge into a response.

    Raises:
        ValueError: If ``style`` is unknown.

    Example:
        >>> from throttlr import Rate, RateLimitResult
        >>> result = RateLimitResult(
        ...     allowed=True, limit=10, remaining=7, reset_after=0.4, rate=Rate(10, 1)
        ... )
        >>> rate_limit_headers(result)
        {'RateLimit-Policy': '"10/s";q=10;w=1', 'RateLimit': '"10/s";r=7;t=1'}
    """
    validate_style(style)
    headers: dict[str, str] = {}

    if style == "ietf":
        policies = list(rates) or ([result.rate] if result.rate is not None else [])
        if policies:
            headers["RateLimit-Policy"] = ", ".join(_policy_item(rate) for rate in policies)
        # Without a rate we cannot name the policy; "default" is the name the
        # draft itself uses in its examples.
        name = _sf_string(str(result.rate)) if result.rate is not None else '"default"'
        headers["RateLimit"] = f"{name};r={result.remaining};t={_seconds(result.reset_after)}"
    elif style == "legacy":
        headers["X-RateLimit-Limit"] = str(result.limit)
        headers["X-RateLimit-Remaining"] = str(result.remaining)
        headers["X-RateLimit-Reset"] = str(_seconds(result.reset_after))

    if not result.allowed:
        # At least 1: "Retry-After: 0" invites an immediate retry storm.
        headers["Retry-After"] = str(max(1, _seconds(result.retry_after)))

    return headers


def validate_style(style: object) -> None:
    """Reject an unknown header style, which would silently send no headers."""
    if style not in ("ietf", "legacy", None):
        raise ValueError(f"headers must be 'ietf', 'legacy' or None, got {style!r}")


def _policy_item(rate: Rate) -> str:
    """One ``RateLimit-Policy`` list member: ``"name";q=<quota>;w=<window>``."""
    # w is an integer number of seconds in the draft; sub-second windows are
    # rounded up to 1 rather than advertised as a meaningless 0.
    window = max(1, math.ceil(rate.period))
    return f"{_sf_string(str(rate))};q={rate.limit};w={window}"


def _seconds(value: float) -> int:
    """Round a duration *up* to whole seconds.

    Rounding down would tell clients to come back slightly too early, which
    guarantees another rejection.
    """
    return math.ceil(value)


def _sf_string(value: str) -> str:
    """Serialize a Structured Field string (RFC 8941 §3.3.3): quote and escape."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'
