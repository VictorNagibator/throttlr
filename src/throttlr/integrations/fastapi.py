"""FastAPI integration: rate limits as dependencies.

Example:
    .. code-block:: python

        from fastapi import Depends, FastAPI
        from throttlr import Limiter, RateLimitResult
        from throttlr.integrations.fastapi import RateLimit, by_header

        app = FastAPI()
        limiter = Limiter()

        @app.get("/search", dependencies=[Depends(RateLimit(limiter, "30/minute"))])
        async def search(q: str) -> list[str]: ...

        # The dependency returns the decision, so an endpoint can use it:
        @app.post("/generate")
        async def generate(
            quota: RateLimitResult = Depends(
                RateLimit(limiter, "10/minute; 500/day", key=by_header("X-API-Key"))
            ),
        ) -> dict[str, int]:
            return {"remaining_today": quota.remaining}

Only Starlette is needed at runtime; FastAPI resolves the dependency itself.
"""

# No ``from __future__ import annotations`` here, on purpose: FastAPI 0.115.2
# to 0.123.5 does not resolve string annotations on a callable instance (it
# has no ``__globals__``), so ``request`` and ``response`` of
# ``RateLimit.__call__`` would be taken for query parameters (422 on every route).
from collections.abc import Mapping
from typing import Any

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response

from throttlr.headers import HeaderStyle, rate_limit_headers
from throttlr.integrations.starlette import (
    CostFunc,
    KeyFunc,
    _resolve,
    by_header,
    by_ip,
    by_network,
)
from throttlr.limiter import Limiter, RateSpec, _normalize_rates, _request_cost_ok, _validate_cost
from throttlr.result import RateLimitResult

__all__ = ["RateLimit", "by_header", "by_ip", "by_network"]


class RateLimit:
    """A FastAPI dependency that enforces a rate limit on a route.

    Args:
        limiter: The limiter to use.
        *rates: Rate specifications, validated when the app starts.
        key: Key function. Defaults to :func:`by_ip`.
        cost: Fixed cost, or a (sync or async) function of the request, e.g.
            to charge by estimated LLM tokens.
        per_route: When true (default) every route has its own counter, keyed
            by method and path *template* (``GET /users/{id}``, so all users
            share one route limit rather than one per URL). Set to false to
            share one counter between all routes using the same rates.
        headers: Header style, see :mod:`throttlr.headers`.

    A ``cost`` function that returns an int below 1 or above the smallest limit
    (typically from a client-controlled value) makes the dependency raise
    ``HTTPException(400, "Invalid request cost")``: nothing is consumed and no
    quota headers are sent. Any other return type is a ``TypeError``.

    With a limiter in shadow mode the dependency never raises and adds no
    headers; the endpoint still receives the (would-be) decision. For an
    invalid cost that is a denial with ``remaining=0``: enforcement would
    refuse the request, and nothing was counted.

    Note:
        Headers on admitted requests are added to FastAPI's temporary
        response, which FastAPI merges into the final response *unless the
        endpoint returns a ``Response`` object itself*. Use
        :class:`~throttlr.integrations.starlette.RateLimitMiddleware` if you
        need headers on such endpoints too.
    """

    __slots__ = ("_cost", "_headers", "_key", "_limiter", "_per_route", "_rates")

    def __init__(
        self,
        limiter: Limiter,
        *rates: RateSpec,
        key: KeyFunc = by_ip,
        cost: int | CostFunc = 1,
        per_route: bool = True,
        headers: HeaderStyle = "ietf",
    ) -> None:
        self._limiter = limiter
        self._rates = _normalize_rates(rates)
        if isinstance(cost, int):
            _validate_cost(cost, self._rates)
        self._key = key
        self._cost = cost
        self._per_route = per_route
        self._headers: HeaderStyle = headers

    async def __call__(self, request: Request, response: Response) -> RateLimitResult:
        """Check the limit for this request; raise ``429`` if it is exceeded.

        FastAPI inspects this signature and injects the request and its
        temporary response.
        """
        key = await _resolve(self._key, request)
        if self._per_route:
            key = f"{_route_id(request)}|{key}"
        cost = self._cost if isinstance(self._cost, int) else await _resolve(self._cost, request)
        if not isinstance(self._cost, int) and not _request_cost_ok(cost, self._rates):
            if self._limiter.shadow:
                return self._invalid_cost()
            raise HTTPException(status_code=400, detail="Invalid request cost")

        result = await self._limiter.hit(key, self._rates, cost=cost)
        if result.shadow:
            # No 429 and no headers: quota headers would make well-behaved
            # clients slow down, enforcing the limit by other means and
            # skewing what shadow mode is there to measure.
            return result
        # A degraded result's quota is unknown: send Retry-After at most.
        style = None if result.degraded else self._headers
        headers = rate_limit_headers(result, self._rates, style)

        if not result.allowed:
            raise HTTPException(status_code=429, detail="Too Many Requests", headers=headers)
        response.headers.update(headers)
        return result

    def _invalid_cost(self) -> RateLimitResult:
        """The would-be refusal of a request with an invalid cost, in shadow mode.

        The backend was not asked, so the quota is unknown: ``remaining`` is 0,
        as in a degraded result.
        """
        rate = min(self._rates, key=lambda r: r.limit)
        return RateLimitResult(
            allowed=False, limit=rate.limit, remaining=0, reset_after=0.0, shadow=True, rate=rate
        )


def _route_id(request: Request) -> str:
    """``METHOD /prefix/{template}`` of the matched route, or the raw path as a fallback.

    Nothing in it may come from the URL itself: a client that could change its
    key by changing the URL would get a fresh quota each time. Two things are
    added to ``route.path``: the ``include_router`` prefix, which FastAPI 0.137
    and later no longer puts there, and the handler's name inside a mounted
    application, whose routes do not know where they are mounted.
    """
    scope = request.scope
    path = getattr(scope.get("route"), "path", None)
    # An empty path is a template too: `@router.get("")` under a router prefix.
    if path is None:
        return f"{request.method} {request.url.path}"
    return f"{request.method} {_mounted_handler(scope)}{_include_prefix(scope)}{path}"


def _include_prefix(scope: Mapping[str, Any]) -> str:
    """Prefix given to ``include_router``, accumulated over nested includes.

    FastAPI 0.137 keeps it only in private scope data, so every step is
    checked and a missing or unexpected shape yields ``""`` (the old behaviour).
    """
    info = scope.get("fastapi")
    included = info.get("included_router") if isinstance(info, dict) else None
    prefix = getattr(getattr(included, "include_context", None), "prefix", None)
    return prefix.rstrip("/") if isinstance(prefix, str) else ""


def _mounted_handler(scope: Mapping[str, Any]) -> str:
    """``[module.function]`` of the handler if it is in a mounted app, else ``""``.

    It tells the routes of different mounted applications apart. The mount
    path would be more obvious, but the scope only has it with its parameters
    filled in: under ``app.mount("/tenants/{tenant}", sub)`` a client could
    invent tenants to escape the limit.
    """
    # Starlette's Mount sets this key; a deployment root_path alone does not.
    if "app_root_path" not in scope:
        return ""
    endpoint = scope.get("endpoint")
    name = getattr(endpoint, "__qualname__", type(endpoint).__qualname__)
    return f"[{getattr(endpoint, '__module__', '')}.{name}]"
