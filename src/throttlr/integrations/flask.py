"""Flask integration: a view decorator and an extension for a global limit.

Requires the ``flask`` extra and a :class:`~throttlr.sync.SyncLimiter`.

Example:
    .. code-block:: python

        from flask import Flask, request
        from throttlr import Limiter, SyncLimiter
        from throttlr.integrations.flask import RateLimit, RateLimitExtension, by_header

        app = Flask(__name__)
        limiter = SyncLimiter(Limiter())

        # One limit for every request, except health checks.
        RateLimitExtension(app, limiter=limiter, rates="100/minute",
                           exempt=lambda: request.path == "/health")

        # A stricter limit on one view, keyed by API key.
        @app.post("/generate")
        @RateLimit(limiter, "10/minute; 500/day", key=by_header("X-API-Key"))
        def generate() -> dict[str, str]:
            return {"status": "ok"}

Denied requests get a ``429`` JSON response with ``Retry-After``; admitted ones
get the rate limit headers. The decision is in ``flask.g.rate_limit`` (``None``
when a ``cost`` function returned an int outside ``1..smallest limit``: that
request gets a ``400`` and consumes nothing).
"""

from __future__ import annotations

import functools
import hashlib
import inspect
from collections.abc import Callable
from typing import Any, TypeAlias, TypeVar

from flask import Flask, Request, Response, after_this_request, g, jsonify, request

from throttlr._ip import ip_key, validate_prefixes
from throttlr.headers import HeaderStyle, rate_limit_headers
from throttlr.limiter import RateSpec, _normalize_rates, _request_cost_ok, _validate_cost
from throttlr.rate import Rate
from throttlr.result import RateLimitResult
from throttlr.sync import SyncLimiter

__all__ = [
    "CostFunc",
    "KeyFunc",
    "RateLimit",
    "RateLimitExtension",
    "by_header",
    "by_ip",
    "by_network",
]

#: Derives the limiter key from a request.
KeyFunc: TypeAlias = Callable[[Request], str]
#: Derives the cost of a request (e.g. from its body size).
CostFunc: TypeAlias = Callable[[Request], int]

F = TypeVar("F", bound=Callable[..., Any])


# ----------------------------------------------------------------------------
# Key functions
# ----------------------------------------------------------------------------
def by_ip(request: Request) -> str:
    """Key requests by the client's IP address; IPv6 clients by their ``/64``.

    Uses ``request.remote_addr``, the direct peer. Behind a reverse proxy that
    is the proxy, so every client would share one limit: wrap the app in
    Werkzeug's ``ProxyFix`` with the number of proxies you trust, rather than
    reading ``X-Forwarded-For`` yourself. See :func:`by_network` for the IPv6
    rule; a request without an address gets the shared key ``ip:unknown``.
    """
    return ip_key(request.remote_addr)


def by_network(*, ipv4_prefix: int = 32, ipv6_prefix: int = 64) -> KeyFunc:
    """Key requests by the network the client's address belongs to.

    See :func:`throttlr.integrations.starlette.by_network`.

    Raises:
        ValueError: If a prefix is out of range for its address family.
    """
    validate_prefixes(ipv4_prefix, ipv6_prefix)

    def key(request: Request) -> str:
        return ip_key(request.remote_addr, ipv4_prefix=ipv4_prefix, ipv6_prefix=ipv6_prefix)

    return key


def by_header(name: str, *, fallback: KeyFunc = by_ip) -> KeyFunc:
    """Key requests by a header value, typically an API key; the value is hashed.

    See :func:`throttlr.integrations.starlette.by_header`.

    Args:
        name: Header name, case-insensitive.
        fallback: Used when the header is missing. Defaults to :func:`by_ip`.
    """
    label = name.lower()

    def key(request: Request) -> str:
        value = request.headers.get(name)
        if not value:
            return fallback(request)
        digest = hashlib.sha256(value.encode()).hexdigest()[:32]
        return f"{label}:{digest}"

    return key


# ----------------------------------------------------------------------------
# Shared decision logic
# ----------------------------------------------------------------------------
class _Policy:
    """A limit applied to Flask requests: what the decorator and the extension share."""

    __slots__ = ("cost", "headers", "key", "limiter", "rates")

    def __init__(
        self,
        limiter: SyncLimiter,
        rates: tuple[Rate, ...],
        key: KeyFunc,
        cost: int | CostFunc,
        headers: HeaderStyle,
    ) -> None:
        if not isinstance(limiter, SyncLimiter):
            raise TypeError(
                f"expected a SyncLimiter, got {type(limiter).__name__}; "
                "wrap the limiter: SyncLimiter(Limiter(...))"
            )
        if isinstance(cost, int):
            _validate_cost(cost, rates)
        self.limiter = limiter
        self.rates = rates
        self.key = key
        self.cost = cost
        self.headers: HeaderStyle = headers

    def check(
        self, key_prefix: str = ""
    ) -> Response | tuple[RateLimitResult, dict[str, str]] | None:
        """Decide on the current request.

        Returns ``None`` in shadow mode (let the request through untouched), a
        ``400`` response for an invalid request cost, otherwise the result and
        the headers to send.
        """
        key = key_prefix + self.key(request)
        cost = self.cost if isinstance(self.cost, int) else self.cost(request)
        if not isinstance(self.cost, int) and not _request_cost_ok(cost, self.rates):
            g.rate_limit = None  # nothing was counted
            if self.limiter.limiter.shadow:
                return None
            return _invalid_cost()
        result = self.limiter.hit(key, self.rates, cost=cost)
        g.rate_limit = result
        if result.shadow:
            return None
        # A degraded result's quota is unknown: send Retry-After at most.
        style = None if result.degraded else self.headers
        return result, rate_limit_headers(result, self.rates, style)


def _too_many(headers: dict[str, str]) -> Response:
    response = jsonify(detail="Too Many Requests")
    response.status_code = 429
    response.headers.update(headers)
    return response


def _invalid_cost() -> Response:
    response = jsonify(detail="Invalid request cost")
    response.status_code = 400
    return response


def _add_missing(response: Response, headers: dict[str, str]) -> Response:
    for name, value in headers.items():
        # A more specific limit, set earlier, keeps its headers.
        if name not in response.headers:
            response.headers[name] = value
    return response


# ----------------------------------------------------------------------------
# View decorator
# ----------------------------------------------------------------------------
class RateLimit:
    """A decorator that enforces a rate limit on a Flask view.

    Args:
        limiter: The :class:`~throttlr.sync.SyncLimiter` to use.
        *rates: Rate specifications, validated when the decorator is created.
        key: Key function. Defaults to :func:`by_ip`.
        cost: Fixed cost, or a function of the request.
        per_route: When true (default) each view has its own counter, keyed
            by method and URL rule (``GET /users/<int:id>``). Set to false to
            share one counter between all views using this decorator.
        headers: Header style, see :mod:`throttlr.headers`.

    Put it *below* ``@app.route`` so that Flask registers the limited view.
    Async views work too; the limit is checked before the view runs. With a
    limiter in shadow mode the view always runs and no headers are added.
    """

    __slots__ = ("_per_route", "_policy")

    def __init__(
        self,
        limiter: SyncLimiter,
        *rates: RateSpec,
        key: KeyFunc = by_ip,
        cost: int | CostFunc = 1,
        per_route: bool = True,
        headers: HeaderStyle = "ietf",
    ) -> None:
        self._policy = _Policy(limiter, _normalize_rates(rates), key, cost, headers)
        self._per_route = per_route

    def __call__(self, view: F) -> F:
        """Wrap ``view``."""
        if inspect.iscoroutinefunction(view):

            @functools.wraps(view)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
                denied = self._enter()
                if denied is not None:
                    return denied
                return await view(*args, **kwargs)

            return async_wrapper  # type: ignore[return-value]

        @functools.wraps(view)
        def wrapper(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            denied = self._enter()
            if denied is not None:
                return denied
            return view(*args, **kwargs)

        return wrapper  # type: ignore[return-value]

    def _enter(self) -> Response | None:
        """Check the limit; return the 429 response, or schedule the headers."""
        decision = self._policy.check(_route_id() + "|" if self._per_route else "")
        if decision is None:
            return None
        if isinstance(decision, Response):
            return decision
        result, headers = decision
        if not result.allowed:
            return _too_many(headers)

        @after_this_request
        def add_headers(response: Response) -> Response:
            return _add_missing(response, headers)

        return None


def _route_id() -> str:
    """``METHOD /url/<rule>`` of the matched rule, or the raw path as a fallback."""
    rule = request.url_rule.rule if request.url_rule is not None else request.path
    return f"{request.method} {rule}"


# ----------------------------------------------------------------------------
# Extension: one limit for the whole app
# ----------------------------------------------------------------------------
class RateLimitExtension:
    """A Flask extension that applies one limit to every request of an app.

    Args:
        app: The app, or ``None`` to call :meth:`init_app` later (application
            factories).
        limiter: The :class:`~throttlr.sync.SyncLimiter` to use.
        rates: Rate specification, e.g. ``"100/minute"``.
        key: Key function. Defaults to :func:`by_ip`.
        cost: Fixed cost, or a function of the request.
        exempt: Optional predicate, called inside the request context;
            matching requests are not limited (health checks, static files...).
        headers: Header style, see :mod:`throttlr.headers`.

    Headers set by a :class:`RateLimit` on the view are kept: the more
    specific limit wins.
    """

    __slots__ = ("_exempt", "_policy")

    def __init__(
        self,
        app: Flask | None = None,
        *,
        limiter: SyncLimiter,
        rates: RateSpec,
        key: KeyFunc = by_ip,
        cost: int | CostFunc = 1,
        exempt: Callable[[], bool] | None = None,
        headers: HeaderStyle = "ietf",
    ) -> None:
        self._policy = _Policy(limiter, _normalize_rates([rates]), key, cost, headers)
        self._exempt = exempt
        if app is not None:
            self.init_app(app)

    def init_app(self, app: Flask) -> None:
        """Register the limit with ``app``."""
        app.before_request(self._before)
        app.after_request(self._after)
        app.extensions["throttlr"] = self

    def _before(self) -> Response | None:
        if self._exempt is not None and self._exempt():
            return None
        decision = self._policy.check()
        if decision is None:
            return None
        if isinstance(decision, Response):
            return decision
        result, headers = decision
        if not result.allowed:
            return _too_many(headers)
        g._throttlr_headers = headers
        return None

    @staticmethod
    def _after(response: Response) -> Response:
        headers: dict[str, str] | None = g.pop("_throttlr_headers", None)
        if headers is not None:
            _add_missing(response, headers)
        return response
