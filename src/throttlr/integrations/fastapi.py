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
from throttlr.limiter import Limiter, RateSpec, _normalize_rates, _validate_cost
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

    With a limiter in shadow mode the dependency never raises and adds no
    headers; the endpoint still receives the (would-be) decision.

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


def _route_id(request: Request) -> str:
    """``METHOD /path/{template}`` of the matched route, or the raw path as a fallback."""
    route = request.scope.get("route")
    path = getattr(route, "path", None) or request.url.path
    return f"{request.method} {path}"
