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
import inspect
from collections.abc import Callable
from typing import Any, TypeAlias, TypeVar

from flask import Flask, Request, Response, after_this_request, g, jsonify, request

from throttlr._http import (
    Answer,
    SyncPolicy,
    add_missing,
    exempt_verdict,
    header_key,
    reject_async,
    route_method,
)
from throttlr._ip import ip_key, validate_prefixes
from throttlr.headers import HeaderStyle
from throttlr.limiter import RateSpec, _normalize_rates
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

    def key(request: Request) -> str:
        value = request.headers.get(name)
        if not value:
            return fallback(request)
        return header_key(name, value)

    return key


# ----------------------------------------------------------------------------
# Shared by the decorator and the extension
# ----------------------------------------------------------------------------
def _check(policy: SyncPolicy[Request], key_prefix: str = "") -> tuple[Response | None, Answer]:
    """Decide on the current request; return the refusal, if any, and the answer."""
    # The request itself, not Flask's proxy to it.
    g.rate_limit, answer = policy.decide(request._get_current_object(), key_prefix)  # type: ignore[attr-defined]
    if answer.status is None:
        return None, answer
    response = jsonify(detail=answer.detail)
    response.status_code = answer.status
    response.headers.update(answer.headers)
    return response, answer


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
        self._policy = SyncPolicy(limiter, _normalize_rates(rates), key, cost, headers)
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
        """Check the limit; return the refusal, or schedule the headers."""
        denied, answer = _check(self._policy, _route_id() + "|" if self._per_route else "")
        if denied is not None:
            return denied

        @after_this_request
        def add_headers(response: Response) -> Response:
            add_missing(response.headers, answer.headers)
            return response

        return None


def _route_id() -> str:
    """``METHOD /url/<rule>`` of the matched rule, or the raw path as a fallback."""
    rule = request.url_rule.rule if request.url_rule is not None else request.path
    return f"{route_method(request.method)} {rule}"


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
        self._policy = SyncPolicy(limiter, _normalize_rates([rates]), key, cost, headers)
        reject_async(exempt)
        self._exempt = exempt
        if app is not None:
            self.init_app(app)

    def init_app(self, app: Flask) -> None:
        """Register the limit with ``app``."""
        app.before_request(self._before)
        app.after_request(self._after)
        app.extensions["throttlr"] = self

    def _before(self) -> Response | None:
        if self._exempt is not None and exempt_verdict(self._exempt()):
            return None
        denied, answer = _check(self._policy)
        if denied is not None:
            return denied
        g._throttlr_headers = answer.headers
        return None

    @staticmethod
    def _after(response: Response) -> Response:
        headers: dict[str, str] | None = g.pop("_throttlr_headers", None)
        if headers is not None:
            add_missing(response.headers, headers)
        return response
