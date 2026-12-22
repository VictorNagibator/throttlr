from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi import Depends, FastAPI
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, StreamingResponse
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from throttlr import Limiter, ManualClock, MemoryBackend
from throttlr.integrations.fastapi import RateLimit
from throttlr.integrations.starlette import RateLimitMiddleware


@pytest.fixture
def limiter() -> Limiter:
    return Limiter(MemoryBackend(clock=ManualClock()))


def client_for(app: object) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, client=("10.0.0.1", 1))  # type: ignore[arg-type]
    return httpx.AsyncClient(transport=transport, base_url="http://test")


async def hello(request: Request) -> PlainTextResponse:
    return PlainTextResponse("hello")


async def stream(request: Request) -> StreamingResponse:
    async def chunks() -> AsyncIterator[str]:
        for part in ("a", "b", "c"):
            yield part

    return StreamingResponse(chunks())


def make_app(limiter: Limiter, **kwargs: object) -> Starlette:
    app = Starlette(routes=[Route("/", hello), Route("/health", hello), Route("/stream", stream)])
    app.add_middleware(RateLimitMiddleware, limiter=limiter, **kwargs)  # type: ignore[arg-type]
    return app


async def test_limits_every_route_with_one_counter(limiter: Limiter) -> None:
    app = make_app(limiter, rates="2/minute")
    async with client_for(app) as client:
        first = await client.get("/")
        assert first.text == "hello"
        assert first.headers["RateLimit"] == '"2/m";r=1;t=30'
        assert (await client.get("/stream")).status_code == 200
        denied = await client.get("/")
        assert denied.status_code == 429
        assert denied.json() == {"detail": "Too Many Requests"}
        assert denied.headers["Retry-After"] == "30"


async def test_streaming_responses_pass_through_intact(limiter: Limiter) -> None:
    app = make_app(limiter, rates="10/minute")
    async with client_for(app) as client:
        response = await client.get("/stream")
        assert response.text == "abc"
        assert "RateLimit" in response.headers


async def test_exempt_requests_are_not_counted(limiter: Limiter) -> None:
    app = make_app(limiter, rates="1/minute", exempt=lambda r: r.url.path == "/health")
    async with client_for(app) as client:
        for _ in range(5):
            response = await client.get("/health")
            assert response.status_code == 200
            assert "RateLimit" not in response.headers
        assert (await client.get("/")).status_code == 200


async def test_async_exempt_predicate(limiter: Limiter) -> None:
    async def is_health(request: Request) -> bool:
        return request.url.path == "/health"

    app = make_app(limiter, rates="1/minute", exempt=is_health)
    async with client_for(app) as client:
        assert [(await client.get("/health")).status_code for _ in range(3)] == [200] * 3
        assert [(await client.get("/")).status_code for _ in range(2)] == [200, 429]


async def test_dynamic_cost(limiter: Limiter) -> None:
    app = make_app(limiter, rates="10/minute", cost=lambda r: int(r.headers.get("x-cost", "1")))
    async with client_for(app) as client:
        assert (await client.get("/", headers={"x-cost": "8"})).status_code == 200
        assert (await client.get("/", headers={"x-cost": "3"})).status_code == 429
        assert (await client.get("/", headers={"x-cost": "2"})).status_code == 200


async def test_cost_from_the_body_leaves_it_to_the_application(limiter: Limiter) -> None:
    async def body_size(request: Request) -> int:
        return len(await request.body())

    async def echo(request: Request) -> PlainTextResponse:
        return PlainTextResponse(await request.body())

    async def chunks() -> AsyncIterator[bytes]:
        yield b"abc"
        yield b"def"

    app = Starlette(routes=[Route("/", echo, methods=["POST"])])
    app.add_middleware(RateLimitMiddleware, limiter=limiter, rates="10/minute", cost=body_size)
    async with client_for(app) as client:
        response = await client.post("/", content=chunks())
        assert response.text == "abcdef"
        assert response.headers["RateLimit"].startswith('"10/m";r=4')
        assert (await client.post("/", content=b"12345")).status_code == 429


async def test_route_level_headers_take_precedence(limiter: Limiter) -> None:
    app = FastAPI()

    @app.get("/strict", dependencies=[Depends(RateLimit(limiter, "3/minute"))])
    async def strict() -> str:
        return "ok"

    app.add_middleware(RateLimitMiddleware, limiter=limiter, rates="100/minute")
    async with client_for(app) as client:
        response = await client.get("/strict")
        assert response.headers["RateLimit"] == '"3/m";r=2;t=20'


async def test_non_http_scopes_are_ignored(limiter: Limiter) -> None:
    seen: list[str] = []

    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        seen.append(scope["type"])

    middleware = RateLimitMiddleware(inner, limiter=limiter, rates="1/minute")

    async def noop_receive() -> dict[str, str]:
        return {}

    async def noop_send(message: object) -> None: ...

    for _ in range(3):
        await middleware({"type": "lifespan"}, noop_receive, noop_send)
    assert seen == ["lifespan"] * 3


def test_invalid_configuration_fails_at_startup(limiter: Limiter) -> None:
    async def inner(scope: Scope, receive: Receive, send: Send) -> None: ...

    with pytest.raises(ValueError, match="could never pass"):
        RateLimitMiddleware(inner, limiter=limiter, rates="2/minute", cost=3)


def cost_from_query(request: Request) -> int:
    return int(request.query_params["cost"])


@pytest.mark.parametrize("cost", [6, 999999999, 0, -3])
async def test_middleware_invalid_request_cost_is_400_and_consumes_nothing(
    limiter: Limiter, cost: int
) -> None:
    app = make_app(limiter, rates="5/minute", cost=cost_from_query)
    async with client_for(app) as client:
        bad = await client.get("/", params={"cost": cost})
        assert bad.status_code == 400
        assert bad.json() == {"detail": "Invalid request cost"}
        assert "RateLimit" not in bad.headers
        assert "RateLimit-Policy" not in bad.headers
        assert "Retry-After" not in bad.headers
        # Nothing was consumed: the whole quota is still there.
        assert (await client.get("/", params={"cost": 5})).status_code == 200


async def test_middleware_invalid_request_cost_in_shadow_mode_passes() -> None:
    limiter = Limiter(MemoryBackend(clock=ManualClock()), shadow=True)
    app = make_app(limiter, rates="5/minute", cost=cost_from_query)
    async with client_for(app) as client:
        response = await client.get("/", params={"cost": 999})
        assert response.status_code == 200
        assert "RateLimit" not in response.headers
        # Not counted: a full-quota request is still admitted without a would-be denial.
        assert (await limiter.peek("ip:10.0.0.1", "5/minute", cost=5)).remaining == 5


async def test_middleware_non_int_cost_is_a_type_error(limiter: Limiter) -> None:
    app = make_app(limiter, rates="5/minute", cost=lambda request: "3")
    async with client_for(app) as client:
        with pytest.raises(TypeError):
            await client.get("/")
