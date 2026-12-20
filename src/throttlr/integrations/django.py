"""Django integration: a view decorator and a middleware for a global limit.

Requires the ``django`` extra and a :class:`~throttlr.sync.SyncLimiter`.

Example:
    .. code-block:: python

        # myproject/limits.py
        from throttlr import Limiter, SyncLimiter
        from throttlr.backends import RedisBackend

        limiter = SyncLimiter(Limiter(RedisBackend.from_url("redis://localhost:6379/0")))

        # views.py
        from throttlr.integrations.django import rate_limit, by_header
        from myproject.limits import limiter

        @rate_limit(limiter, "10/minute; 500/day", key=by_header("X-API-Key"))
        def generate(request): ...

        # settings.py: one limit for every request
        MIDDLEWARE = [..., "throttlr.integrations.django.RateLimitMiddleware"]
        THROTTLR = {
            "LIMITER": "myproject.limits.limiter",
            "RATES": "100/minute",
            "EXEMPT": "myproject.limits.is_health_check",  # optional
        }

Denied requests get a ``429`` JSON response with ``Retry-After``; admitted ones
get the rate limit headers. The decision is in ``request.rate_limit`` (``None``
when a ``cost`` function returned an int outside ``1..smallest limit``: that
request gets a ``400`` and consumes nothing).
"""

from __future__ import annotations

import functools
import hashlib
import inspect
from collections.abc import Callable
from typing import Any, TypeAlias, TypeVar

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils.module_loading import import_string

from throttlr._ip import ip_key, validate_prefixes
from throttlr.headers import HeaderStyle, rate_limit_headers
from throttlr.limiter import RateSpec, _normalize_rates, _request_cost_ok, _validate_cost
from throttlr.rate import Rate
from throttlr.sync import SyncLimiter

__all__ = [
    "CostFunc",
    "KeyFunc",
    "RateLimitMiddleware",
    "by_header",
    "by_ip",
    "by_network",
    "rate_limit",
]

#: Derives the limiter key from a request.
KeyFunc: TypeAlias = Callable[[HttpRequest], str]
#: Derives the cost of a request.
CostFunc: TypeAlias = Callable[[HttpRequest], int]

F = TypeVar("F", bound=Callable[..., Any])


# ----------------------------------------------------------------------------
# Key functions
# ----------------------------------------------------------------------------
def by_ip(request: HttpRequest) -> str:
    """Key requests by the client's IP address; IPv6 clients by their ``/64``.

    Uses ``REMOTE_ADDR``, the direct peer. Behind a reverse proxy that is the
    proxy, so every client would share one limit. Set ``REMOTE_ADDR`` from
    the proxy's header in a middleware of your own, or in the WSGI/ASGI
    server, only for proxies you trust: clients can forge
    ``X-Forwarded-For``. See :func:`by_network` for the IPv6 rule.
    """
    return ip_key(request.META.get("REMOTE_ADDR"))


def by_network(*, ipv4_prefix: int = 32, ipv6_prefix: int = 64) -> KeyFunc:
    """Key requests by the network the client's address belongs to.

    See :func:`throttlr.integrations.starlette.by_network`.

    Raises:
        ValueError: If a prefix is out of range for its address family.
    """
    validate_prefixes(ipv4_prefix, ipv6_prefix)

    def key(request: HttpRequest) -> str:
        host = request.META.get("REMOTE_ADDR")
        return ip_key(host, ipv4_prefix=ipv4_prefix, ipv6_prefix=ipv6_prefix)

    return key


def by_header(name: str, *, fallback: KeyFunc = by_ip) -> KeyFunc:
    """Key requests by a header value, typically an API key; the value is hashed.

    See :func:`throttlr.integrations.starlette.by_header`.

    Args:
        name: Header name, case-insensitive.
        fallback: Used when the header is missing. Defaults to :func:`by_ip`.
    """
    label = name.lower()

    def key(request: HttpRequest) -> str:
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
    """A limit applied to Django requests: what the decorator and middleware share."""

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
        self, request: HttpRequest, key_prefix: str = ""
    ) -> tuple[HttpResponse | None, dict[str, str]]:
        """Decide on ``request``.

        Returns the ``429`` response (``400`` for an invalid request cost), or
        ``None`` to let the request through, and the headers to add to the view's response.
        """
        key = key_prefix + self.key(request)
        cost = self.cost if isinstance(self.cost, int) else self.cost(request)
        if not isinstance(self.cost, int) and not _request_cost_ok(cost, self.rates):
            request.rate_limit = None  # type: ignore[attr-defined]  # nothing was counted
            if self.limiter.limiter.shadow:
                return None, {}
            return JsonResponse({"detail": "Invalid request cost"}, status=400), {}
        result = self.limiter.hit(key, self.rates, cost=cost)
        request.rate_limit = result  # type: ignore[attr-defined]
        if result.shadow:
            return None, {}
        # A degraded result's quota is unknown: send Retry-After at most.
        style = None if result.degraded else self.headers
        headers = rate_limit_headers(result, self.rates, style)
        if result.allowed:
            return None, headers
        response = JsonResponse({"detail": "Too Many Requests"}, status=429)
        _add_missing(response, headers)
        return response, {}


def _add_missing(response: HttpResponse, headers: dict[str, str]) -> HttpResponse:
    for name, value in headers.items():
        # A more specific limit, set earlier, keeps its headers.
        if name not in response.headers:
            response.headers[name] = value
    return response


# ----------------------------------------------------------------------------
# View decorator
# ----------------------------------------------------------------------------
def rate_limit(
    limiter: SyncLimiter,
    *rates: RateSpec,
    key: KeyFunc = by_ip,
    cost: int | CostFunc = 1,
    per_route: bool = True,
    headers: HeaderStyle = "ietf",
) -> Callable[[F], F]:
    """Enforce a rate limit on a Django view (a function view, or ``as_view()``).

    Args:
        limiter: The :class:`~throttlr.sync.SyncLimiter` to use.
        *rates: Rate specifications, validated when the decorator is created.
        key: Key function. Defaults to :func:`by_ip`.
        cost: Fixed cost, or a function of the request.
        per_route: When true (default) each view has its own counter, keyed
            by method and URL pattern (``GET users/<int:pk>/``). Set to false
            to share one counter between all views using this decorator.
        headers: Header style, see :mod:`throttlr.headers`.

    Async views work too: the limiter is called in a worker thread, so the
    event loop is not blocked. With a limiter in shadow mode the view always
    runs and no headers are added.
    """
    policy = _Policy(limiter, _normalize_rates(rates), key, cost, headers)

    def enter(request: HttpRequest) -> tuple[HttpResponse | None, dict[str, str]]:
        return policy.check(request, _route_id(request) + "|" if per_route else "")

    def decorator(view: F) -> F:
        if inspect.iscoroutinefunction(view):

            @functools.wraps(view)
            async def async_wrapper(
                request: HttpRequest,
                *args: Any,  # noqa: ANN401
                **kwargs: Any,  # noqa: ANN401
            ) -> HttpResponse:
                denied, extra = await sync_to_async(enter, thread_sensitive=False)(request)
                if denied is not None:
                    return denied
                response: HttpResponse = await view(request, *args, **kwargs)
                return _add_missing(response, extra)

            return async_wrapper  # type: ignore[return-value]

        @functools.wraps(view)
        def wrapper(
            request: HttpRequest,
            *args: Any,  # noqa: ANN401
            **kwargs: Any,  # noqa: ANN401
        ) -> HttpResponse:
            denied, extra = enter(request)
            if denied is not None:
                return denied
            response: HttpResponse = view(request, *args, **kwargs)
            return _add_missing(response, extra)

        return wrapper  # type: ignore[return-value]

    return decorator


def _route_id(request: HttpRequest) -> str:
    """``METHOD pattern`` of the resolved URL, or the raw path as a fallback."""
    match = request.resolver_match
    route = match.route if match is not None and match.route else request.path
    return f"{request.method} {route}"


# ----------------------------------------------------------------------------
# Middleware: one limit for every request
# ----------------------------------------------------------------------------
class RateLimitMiddleware:
    """Django middleware that applies one limit to every request.

    Configured by the ``THROTTLR`` setting, a dict:

    ``LIMITER`` (required)
        The :class:`~throttlr.sync.SyncLimiter`, or its dotted path.
    ``RATES`` (required)
        Rate specification, e.g. ``"100/minute"``.
    ``KEY``
        Key function or its dotted path. Defaults to :func:`by_ip`.
    ``COST``
        A fixed cost, or a function of the request (or its dotted path).
    ``EXEMPT``
        A predicate on the request (or its dotted path); matching requests are
        not limited.
    ``HEADERS``
        Header style, see :mod:`throttlr.headers`. Defaults to ``"ietf"``.

    Headers set by :func:`rate_limit` on the view are kept: the more specific
    limit wins. The settings are read once, when Django creates the
    middleware, so a mistake fails at startup.

    Raises:
        ImproperlyConfigured: If the setting is missing or invalid.
    """

    sync_capable = True
    async_capable = False

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self._get_response = get_response
        config: dict[str, Any] = getattr(settings, "THROTTLR", None) or {}
        try:
            limiter = _load(config["LIMITER"])
            rates = config["RATES"]
        except KeyError as exc:
            raise ImproperlyConfigured(f"settings.THROTTLR needs {exc.args[0]!r}") from None
        cost = config.get("COST", 1)
        exempt = config.get("EXEMPT")
        try:
            self._policy = _Policy(
                limiter,
                _normalize_rates([rates]),
                _load(config.get("KEY", by_ip)),
                cost if isinstance(cost, int) else _load(cost),
                config.get("HEADERS", "ietf"),
            )
        except (TypeError, ValueError) as exc:
            raise ImproperlyConfigured(f"settings.THROTTLR is invalid: {exc}") from exc
        self._exempt: Callable[[HttpRequest], bool] | None = (
            None if exempt is None else _load(exempt)
        )

    def __call__(self, request: HttpRequest) -> HttpResponse:
        """Handle one request."""
        if self._exempt is not None and self._exempt(request):
            return self._get_response(request)
        denied, extra = self._policy.check(request)
        if denied is not None:
            return denied
        return _add_missing(self._get_response(request), extra)


def _load(value: Any) -> Any:  # noqa: ANN401 - whatever the setting names
    """Import a dotted path; return anything else as it is."""
    return import_string(value) if isinstance(value, str) else value
