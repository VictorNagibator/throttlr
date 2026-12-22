"""The decision logic shared by the web integrations.

Each framework has its own request, response and way to add headers, but what
a limit *means* over HTTP is the same everywhere: which costs are a client
error, when quota headers may be sent, what shadow mode hides. Keeping that
here means a fix reaches every integration at once.
"""

from __future__ import annotations

import functools
import hashlib
import inspect
from collections.abc import Callable, Mapping
from typing import Generic, NamedTuple, Protocol, TypeVar

from throttlr.headers import HeaderStyle, rate_limit_headers, validate_style
from throttlr.limiter import _request_cost_ok, _validate_cost
from throttlr.rate import Rate
from throttlr.result import RateLimitResult
from throttlr.sync import SyncLimiter

__all__ = [
    "Answer",
    "HttpPolicy",
    "SyncPolicy",
    "add_missing",
    "exempt_verdict",
    "header_key",
    "reject_async",
    "route_method",
]

RequestT = TypeVar("RequestT")

_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"})


class Answer(NamedTuple):
    """What to do with a request, in framework-neutral terms."""

    #: Status of the refusal, or ``None`` to let the request through.
    status: int | None
    #: The ``detail`` of the refusal's JSON body.
    detail: str
    #: Headers for the refusal, or to add to the response of the application.
    headers: dict[str, str]


#: Let the request through and leave its response alone.
_PASS = Answer(None, "", {})


class HttpPolicy:
    """Rates, cost and header style of one limit, validated when it is configured."""

    __slots__ = ("headers", "rates")

    def __init__(
        self, rates: tuple[Rate, ...], cost: int | Callable[..., object], headers: HeaderStyle
    ) -> None:
        if not callable(cost):
            _validate_cost(cost, rates)
        validate_style(headers)
        self.rates = rates
        self.headers: HeaderStyle = headers

    def check_cost(self, cost: int, *, shadow: bool) -> Answer | None:
        """Return the answer to a request whose cost is invalid, ``None`` if it is fine.

        Shadow mode never blocks, so there the request passes, uncounted.
        """
        if _request_cost_ok(cost, self.rates):
            return None
        return _PASS if shadow else Answer(400, "Invalid request cost", {})

    def answer(self, result: RateLimitResult) -> Answer:
        """Translate a decision of the limiter."""
        if result.shadow:
            # No headers either: they would make well-behaved clients slow
            # down, enforcing the limit by other means and skewing what
            # shadow mode is there to measure.
            return _PASS
        # A degraded result's quota is unknown: send Retry-After at most.
        style = None if result.degraded else self.headers
        headers = rate_limit_headers(result, self.rates, style)
        if result.allowed:
            return Answer(None, "", headers)
        return Answer(429, "Too Many Requests", headers)


class SyncPolicy(HttpPolicy, Generic[RequestT]):
    """A policy with everything needed to decide, for the synchronous frameworks."""

    __slots__ = ("cost", "key", "limiter")

    def __init__(
        self,
        limiter: SyncLimiter,
        rates: tuple[Rate, ...],
        key: Callable[[RequestT], str],
        cost: int | Callable[[RequestT], int],
        headers: HeaderStyle,
    ) -> None:
        if not isinstance(limiter, SyncLimiter):
            raise TypeError(
                f"expected a SyncLimiter, got {type(limiter).__name__}; "
                "wrap the limiter: SyncLimiter(Limiter(...))"
            )
        super().__init__(rates, cost, headers)
        self.limiter = limiter
        self.key = key
        self.cost = cost

    def decide(
        self, request: RequestT, key_prefix: str = ""
    ) -> tuple[RateLimitResult | None, Answer]:
        """Charge ``request``; the result is ``None`` if its cost was invalid."""
        key = key_prefix + self.key(request)
        cost = self.cost if isinstance(self.cost, int) else self.cost(request)
        invalid = self.check_cost(cost, shadow=self.limiter.limiter.shadow)
        if invalid is not None:
            return None, invalid
        result = self.limiter.hit(key, self.rates, cost=cost)
        return result, self.answer(result)


class _Headers(Protocol):
    """The part of a header collection that every framework's class has."""

    def __contains__(self, name: str, /) -> bool: ...

    def __setitem__(self, name: str, value: str, /) -> None: ...


def add_missing(target: _Headers, headers: Mapping[str, str]) -> None:
    """Add ``headers`` to a response, keeping those a more specific limit already set."""
    for name, value in headers.items():
        if name not in target:
            target[name] = value


def header_key(name: str, value: str) -> str:
    """Limiter key for a header value, hashed: the value is often a secret."""
    digest = hashlib.sha256(value.encode()).hexdigest()[:32]
    return f"{name.lower()}:{digest}"


def route_method(method: str) -> str:
    """The method as it appears in a per-route key, from a bounded set.

    The client chooses the method, and a Django view accepts any by default,
    so a key with the raw value would give a fresh quota for every invented
    one. ``HEAD`` runs the same view as ``GET`` and shares its counter.
    """
    if method == "HEAD":
        return "GET"
    return method if method in _METHODS else "OTHER"


def reject_async(predicate: object) -> None:
    """Refuse an async ``exempt`` predicate where only a sync one can be called.

    Its coroutine would be truthy, so it would silently exempt every request.
    An object with an async ``__call__`` is refused too; what cannot be seen
    before the call (a lambda returning a coroutine) is left to
    :func:`exempt_verdict`.
    """
    func = predicate
    while isinstance(func, functools.partial):
        func = func.func
    if inspect.iscoroutinefunction(func) or inspect.iscoroutinefunction(
        getattr(func, "__call__", None)  # noqa: B004 - the method itself, not whether it exists
    ):
        raise TypeError(f"exempt must be a regular function, got the async {predicate!r}")


def exempt_verdict(verdict: object) -> bool:
    """Whether a sync ``exempt`` predicate exempts the request.

    An awaitable is an error, not a yes: see :func:`reject_async`.
    """
    if inspect.isawaitable(verdict):
        if inspect.iscoroutine(verdict):
            verdict.close()  # or Python warns that it was never awaited
        raise TypeError("exempt must return a bool, got an awaitable; use a regular function")
    return bool(verdict)
