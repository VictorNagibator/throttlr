"""Starlette / generic ASGI integration: key functions and a global middleware.

Example:
    .. code-block:: python

        from starlette.applications import Starlette
        from throttlr import Limiter
        from throttlr.integrations.starlette import RateLimitMiddleware

        app = Starlette()
        app.add_middleware(
            RateLimitMiddleware,
            limiter=Limiter(),
            rates="100/minute",
            exempt=lambda request: request.url.path == "/health",
        )
"""

from __future__ import annotations

import inspect
from collections import deque
from collections.abc import Awaitable, Callable
from typing import TypeAlias, TypeVar

from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from throttlr._http import Answer, HttpPolicy, add_missing, header_key
from throttlr._ip import ip_key, validate_prefixes
from throttlr.headers import HeaderStyle
from throttlr.limiter import Limiter, RateSpec, _normalize_rates

__all__ = [
    "CostFunc",
    "ExemptFunc",
    "KeyFunc",
    "RateLimitMiddleware",
    "by_header",
    "by_ip",
    "by_network",
]

#: Derives the limiter key from a request; may be sync or async.
KeyFunc: TypeAlias = Callable[[Request], "str | Awaitable[str]"]
#: Derives the cost of a request (e.g. from its body size); may be sync or async.
CostFunc: TypeAlias = Callable[[Request], "int | Awaitable[int]"]
#: Tells whether a request is not limited; may be sync or async.
ExemptFunc: TypeAlias = Callable[[Request], "bool | Awaitable[bool]"]

T = TypeVar("T")


# ----------------------------------------------------------------------------
# Key functions
# ----------------------------------------------------------------------------
def by_ip(request: Request) -> str:
    """Key requests by the client's IP address; IPv6 clients by their ``/64``.

    The same as ``by_network()`` with its defaults; see :func:`by_network` for
    why IPv6 clients are keyed by network.

    Uses the address of the direct peer. Behind a reverse proxy or load
    balancer that is the proxy itself, so every client would share one limit.
    Configure your ASGI server to trust the proxy (``uvicorn
    --proxy-headers --forwarded-allow-ips=...``) instead of reading
    ``X-Forwarded-For`` here: that header is trivially spoofable by clients
    when the proxy is not the only way in.

    A request without a client address (an app served on a Unix socket
    without trusted proxy headers) gets the key ``ip:unknown``, shared by all
    such requests; a warning is logged once to the ``throttlr`` logger.
    """
    return ip_key(request.client.host if request.client is not None else None)


def by_network(*, ipv4_prefix: int = 32, ipv6_prefix: int = 64) -> KeyFunc:
    """Key requests by the network the client's address belongs to.

    One subscriber usually gets a whole IPv6 ``/64`` (or even a ``/56``) and
    can use any address in it. Keyed by full address, such a client could
    switch addresses to get a fresh quota on every request, so IPv6 clients
    are keyed by their ``/64`` by default. IPv4-mapped IPv6 addresses count as
    IPv4.

    Args:
        ipv4_prefix: Network bits that identify an IPv4 client. Defaults to
            32, the full address; lower it to limit whole networks.
        ipv6_prefix: Network bits that identify an IPv6 client. Defaults to
            64; use 56 or 48 to be stricter, 128 to key by full address.

    Raises:
        ValueError: If a prefix is out of range for its address family.

    Example:
        .. code-block:: python

            RateLimitMiddleware(app, limiter=limiter, rates="100/minute",
                                key=by_network(ipv6_prefix=56))
    """
    validate_prefixes(ipv4_prefix, ipv6_prefix)

    def key(request: Request) -> str:
        host = request.client.host if request.client is not None else None
        return ip_key(host, ipv4_prefix=ipv4_prefix, ipv6_prefix=ipv6_prefix)

    return key


def by_header(name: str, *, fallback: KeyFunc = by_ip) -> KeyFunc:
    """Key requests by a header value, typically an API key.

    The value is **hashed** before it becomes part of a storage key: keys are
    visible to anyone who can list Redis keys or read its logs, and API keys
    are secrets.

    The value is not checked. Unless something in front of the limit rejects
    unknown keys, a client can send a new one with every request to get a
    fresh quota: add a limit by :func:`by_ip` as well.

    Args:
        name: Header name, case-insensitive (e.g. ``"X-API-Key"``).
        fallback: Used when the header is missing. Defaults to :func:`by_ip`,
            so anonymous clients are still limited.
    """

    def key(request: Request) -> str | Awaitable[str]:
        value = request.headers.get(name)
        if not value:
            return fallback(request)
        return header_key(name, value)

    return key


async def _resolve(func: Callable[[Request], T | Awaitable[T]], request: Request) -> T:
    """Call a sync-or-async request callback and return its value."""
    value = func(request)
    if inspect.isawaitable(value):
        return await value
    return value


# ----------------------------------------------------------------------------
# Middleware
# ----------------------------------------------------------------------------
class _ReplayableReceive:
    """An ASGI ``receive`` that gives back the messages read before the app ran.

    A ``key`` or ``cost`` function may read the body, but ASGI delivers it only
    once: without the replay the application would wait for it forever.
    """

    __slots__ = ("_receive", "_recorded")

    def __init__(self, receive: Receive) -> None:
        self._receive = receive
        self._recorded: deque[Message] = deque()

    async def record(self) -> Message:
        """Receive a message for the limiter and keep it for the application."""
        message = await self._receive()
        self._recorded.append(message)
        return message

    async def __call__(self) -> Message:
        """Receive a message for the application: the recorded ones first."""
        return self._recorded.popleft() if self._recorded else await self._receive()


class RateLimitMiddleware:
    """Pure ASGI middleware that applies one limit to every HTTP request.

    Written against raw ASGI rather than ``BaseHTTPMiddleware``, which buffers
    in ways that break streaming responses and context variables. Denied
    requests get a ``429`` JSON response with ``Retry-After``; admitted ones
    get the rate limit headers added to whatever the app returns, unless a
    more specific limit (a route dependency) already set them.

    Args:
        app: The wrapped ASGI application.
        limiter: The limiter to use.
        rates: Rate specification, e.g. ``"100/minute"`` or ``"10/s; 1000/day"``.
        key: Key function. Defaults to :func:`by_ip`.
        cost: Fixed cost, or a function computing it from the request. It may
            read the body, which is then held in memory and passed on to the
            application; ``Content-Length`` is cheaper if the size is enough.
        exempt: Optional predicate, sync or async; matching requests are not limited
            (health checks, metrics endpoints...).
        headers: Header style, see :mod:`throttlr.headers`.

    A ``cost`` function that returns an int below 1 or above the smallest limit
    (typically from a client-controlled value) gets a ``400`` response with the
    detail ``"Invalid request cost"``: nothing is consumed and no quota headers
    are sent. Any other return type is a ``TypeError`` (a bug in the function).

    With a limiter in shadow mode every request passes untouched: no ``429``,
    no ``400`` and no headers.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        limiter: Limiter,
        rates: RateSpec,
        key: KeyFunc = by_ip,
        cost: int | CostFunc = 1,
        exempt: ExemptFunc | None = None,
        headers: HeaderStyle = "ietf",
    ) -> None:
        self._app = app
        self._limiter = limiter
        # Validated here, to fail at startup rather than per request.
        self._policy = HttpPolicy(_normalize_rates([rates]), cost, headers)
        self._key = key
        self._cost = cost
        self._exempt = exempt

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Handle one ASGI connection."""
        # Lifespan and websocket scopes are none of our business.
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        replay = _ReplayableReceive(receive)
        request = Request(scope, replay.record)
        receive = replay
        if self._exempt is not None and await _resolve(self._exempt, request):
            await self._app(scope, receive, send)
            return

        answer = await self._decide(request)
        if answer.status is not None:
            response = JSONResponse(
                {"detail": answer.detail}, status_code=answer.status, headers=answer.headers
            )
            await response(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                add_missing(MutableHeaders(scope=message), answer.headers)
            await send(message)

        await self._app(scope, receive, send_with_headers if answer.headers else send)

    async def _decide(self, request: Request) -> Answer:
        """Charge the request and say what to do with it."""
        key = await _resolve(self._key, request)
        cost = self._cost if isinstance(self._cost, int) else await _resolve(self._cost, request)
        invalid = self._policy.check_cost(cost, shadow=self._limiter.shadow)
        if invalid is not None:
            return invalid
        return self._policy.answer(await self._limiter.hit(key, self._policy.rates, cost=cost))
