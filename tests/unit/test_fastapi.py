from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import PlainTextResponse
from starlette.responses import Response

from throttlr import Limiter, ManualClock, MemoryBackend, RateLimitResult, RateParseError
from throttlr.integrations.fastapi import RateLimit, _route_id, by_header, by_ip


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def limiter(clock: ManualClock) -> Limiter:
    return Limiter(MemoryBackend(clock=clock))


def client_for(app: FastAPI, ip: str = "10.0.0.1", **kwargs: Any) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, client=(ip, 12345), **kwargs)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


@pytest.fixture
async def app_and_client(limiter: Limiter) -> AsyncIterator[tuple[FastAPI, httpx.AsyncClient]]:
    app = FastAPI()
    async with client_for(app) as client:
        yield app, client


async def test_admits_then_returns_429_with_headers(limiter: Limiter) -> None:
    app = FastAPI()

    @app.get("/items", dependencies=[Depends(RateLimit(limiter, "2/minute"))])
    async def items() -> list[int]:
        return [1, 2]

    async with client_for(app) as client:
        first = await client.get("/items")
        assert first.status_code == 200
        assert first.json() == [1, 2]
        assert first.headers["RateLimit-Policy"] == '"2/m";q=2;w=60'
        assert first.headers["RateLimit"] == '"2/m";r=1;t=30'

        await client.get("/items")
        denied = await client.get("/items")
        assert denied.status_code == 429
        assert denied.json() == {"detail": "Too Many Requests"}
        assert denied.headers["Retry-After"] == "30"
        assert denied.headers["RateLimit"].startswith('"2/m";r=0')


async def test_recovers_after_retry_after(limiter: Limiter, clock: ManualClock) -> None:
    app = FastAPI()

    @app.get("/", dependencies=[Depends(RateLimit(limiter, "1/second"))])
    async def root() -> str:
        return "ok"

    async with client_for(app) as client:
        await client.get("/")
        assert (await client.get("/")).status_code == 429
        clock.advance(1)
        assert (await client.get("/")).status_code == 200


async def test_clients_are_limited_separately_by_ip(limiter: Limiter) -> None:
    app = FastAPI()

    @app.get("/", dependencies=[Depends(RateLimit(limiter, "1/minute"))])
    async def root() -> str:
        return "ok"

    async with client_for(app, "1.1.1.1") as alice, client_for(app, "2.2.2.2") as bob:
        assert (await alice.get("/")).status_code == 200
        assert (await bob.get("/")).status_code == 200
        assert (await alice.get("/")).status_code == 429


async def test_per_route_counters_use_the_path_template(limiter: Limiter) -> None:
    app = FastAPI()
    limit = RateLimit(limiter, "1/minute")

    @app.get("/users/{uid}", dependencies=[Depends(limit)])
    async def user(uid: int) -> int:
        return uid

    @app.get("/other", dependencies=[Depends(limit)])
    async def other() -> str:
        return "ok"

    async with client_for(app) as client:
        assert (await client.get("/users/1")).status_code == 200
        # Same route template: shares the counter even though the URL differs.
        assert (await client.get("/users/2")).status_code == 429
        # Different route: its own counter.
        assert (await client.get("/other")).status_code == 200


def _router(limit: RateLimit, **kwargs: Any) -> APIRouter:
    router = APIRouter(**kwargs)

    @router.get("/{item}", dependencies=[Depends(limit)])
    async def item(item: str) -> str:
        return item

    return router


async def _statuses(app: FastAPI, paths: list[str], **kwargs: Any) -> list[int]:
    async with client_for(app, **kwargs) as client:
        return [(await client.get(p)).status_code for p in paths]


async def test_include_router_prefixes_do_not_share_a_counter(limiter: Limiter) -> None:
    app = FastAPI()
    limit = RateLimit(limiter, "1/minute")
    app.include_router(_router(limit), prefix="/users")
    app.include_router(_router(limit), prefix="/orders")
    app.include_router(_router(limit, prefix="/own"))
    paths = ["/users/1", "/orders/1", "/own/1", "/users/2", "/orders/2", "/own/2"]
    assert await _statuses(app, paths) == [200, 200, 200, 429, 429, 429]


async def test_nested_include_router_prefixes(limiter: Limiter) -> None:
    app = FastAPI()
    limit = RateLimit(limiter, "1/minute")
    inner = _router(limit, prefix="/in")
    middle = APIRouter(prefix="/mid")
    middle.include_router(inner, prefix="/x")
    middle.include_router(_router(limit), prefix="/y")
    app.include_router(middle, prefix="/top")
    app.include_router(_router(limit), prefix="/top")
    paths = [
        "/top/mid/x/in/1",
        "/top/mid/y/1",
        "/top/1",
        "/top/mid/x/in/2",
        "/top/mid/y/2",
        "/top/2",
    ]
    assert await _statuses(app, paths) == [200, 200, 200, 429, 429, 429]


async def test_empty_route_path_is_keyed_by_the_prefix_template(limiter: Limiter) -> None:
    router = APIRouter()

    @router.get("", dependencies=[Depends(RateLimit(limiter, "1/minute"))])
    async def root() -> None: ...

    app, sub = FastAPI(), FastAPI()
    app.include_router(router, prefix="/users/{user}")
    sub.include_router(router, prefix="/s")
    app.mount("/tenants/{tenant}", sub)
    # Changing the URL must not give a fresh counter.
    paths = ["/users/1", "/users/2", "/tenants/a/s", "/tenants/b/s"]
    assert await _statuses(app, paths) == [200, 429, 200, 429]


async def test_mounted_apps_do_not_share_a_counter(limiter: Limiter) -> None:
    app = FastAPI()
    limit = RateLimit(limiter, "1/minute")
    users, orders = FastAPI(), FastAPI()

    @users.get("/{item}", dependencies=[Depends(limit)])
    async def get_user(item: str) -> str:
        return item

    @orders.get("/{item}", dependencies=[Depends(limit)])
    async def get_order(item: str) -> str:
        return item

    app.mount("/users", users)
    app.mount("/orders", orders)
    paths = ["/users/1", "/orders/1", "/users/2", "/orders/2"]
    assert await _statuses(app, paths) == [200, 200, 429, 429]


async def test_mount_parameters_do_not_give_a_fresh_counter(limiter: Limiter) -> None:
    app = FastAPI()
    sub = FastAPI()
    sub.include_router(_router(RateLimit(limiter, "1/minute")), prefix="/s")
    app.mount("/tenants/{tenant}", sub)
    paths = ["/tenants/a/s/1", "/tenants/b/s/1", "/tenants/c/s/2"]
    assert await _statuses(app, paths) == [200, 429, 429]


async def test_route_id_is_a_template_without_the_deployment_root_path(limiter: Limiter) -> None:
    ids: list[str] = []

    def record(request: Request) -> None:
        ids.append(_route_id(request))

    router = APIRouter()

    @router.get("/{item}", dependencies=[Depends(record)])
    async def item(item: str) -> str:
        return item

    sub = FastAPI()
    sub.include_router(router, prefix="/s")
    app = FastAPI()
    app.include_router(router, prefix="/users")
    app.mount("/m", sub)
    for root in ("", "/proxy"):
        ids.clear()
        # Servers put the root path in front of the path, as ASGI specifies.
        paths = [root + p for p in ("/users/1", "/users/2", "/m/s/1")]
        await _statuses(app, paths, root_path=root)
        mounted = f"GET [{item.__module__}.{item.__qualname__}]/s/{{item}}"
        assert ids == ["GET /users/{item}", "GET /users/{item}", mounted]


async def test_shared_counter_when_not_per_route(limiter: Limiter) -> None:
    app = FastAPI()
    limit = RateLimit(limiter, "1/minute", per_route=False)

    @app.get("/a", dependencies=[Depends(limit)])
    async def a() -> str:
        return "a"

    @app.get("/b", dependencies=[Depends(limit)])
    async def b() -> str:
        return "b"

    async with client_for(app) as client:
        assert (await client.get("/a")).status_code == 200
        assert (await client.get("/b")).status_code == 429


async def test_endpoint_receives_the_result(limiter: Limiter) -> None:
    app = FastAPI()

    @app.get("/quota")
    async def quota(
        result: RateLimitResult = Depends(RateLimit(limiter, "10/s; 5/minute")),  # noqa: B008
    ) -> dict[str, int]:
        return {"remaining": result.remaining, "limit": result.limit}

    async with client_for(app) as client:
        response = await client.get("/quota")
        assert response.json() == {"remaining": 4, "limit": 5}
        assert response.headers["RateLimit-Policy"] == '"10/s";q=10;w=1, "5/m";q=5;w=60'


async def test_key_by_api_key_header(limiter: Limiter) -> None:
    app = FastAPI()
    limit = RateLimit(limiter, "1/minute", key=by_header("X-API-Key"))

    @app.get("/", dependencies=[Depends(limit)])
    async def root() -> str:
        return "ok"

    async with client_for(app) as client:
        assert (await client.get("/", headers={"X-API-Key": "k1"})).status_code == 200
        assert (await client.get("/", headers={"X-API-Key": "k2"})).status_code == 200
        assert (await client.get("/", headers={"X-API-Key": "k1"})).status_code == 429
        # No header: falls back to the client IP, a separate bucket.
        assert (await client.get("/")).status_code == 200


async def test_async_key_and_dynamic_cost(limiter: Limiter) -> None:
    app = FastAPI()

    async def tenant(request: Request) -> str:
        return f"tenant:{request.query_params['tenant']}"

    async def tokens(request: Request) -> int:
        return int(request.query_params["tokens"])

    limit = RateLimit(limiter, "1000/minute", key=tenant, cost=tokens)

    @app.get("/complete", dependencies=[Depends(limit)])
    async def complete() -> str:
        return "ok"

    async with client_for(app) as client:
        ok = await client.get("/complete", params={"tenant": "t1", "tokens": 700})
        assert ok.status_code == 200
        assert ok.headers["RateLimit"] == '"1000/m";r=300;t=42'
        over = await client.get("/complete", params={"tenant": "t1", "tokens": 400})
        assert over.status_code == 429


async def test_legacy_headers(limiter: Limiter) -> None:
    app = FastAPI()

    @app.get("/", dependencies=[Depends(RateLimit(limiter, "5/minute", headers="legacy"))])
    async def root() -> str:
        return "ok"

    async with client_for(app) as client:
        response = await client.get("/")
        assert response.headers["X-RateLimit-Limit"] == "5"
        assert response.headers["X-RateLimit-Remaining"] == "4"
        assert "RateLimit" not in response.headers


async def test_raw_response_endpoints_still_get_429(limiter: Limiter) -> None:
    app = FastAPI()

    @app.get("/raw", dependencies=[Depends(RateLimit(limiter, "1/minute"))])
    async def raw() -> PlainTextResponse:
        return PlainTextResponse("raw")

    async with client_for(app) as client:
        assert (await client.get("/raw")).text == "raw"
        assert (await client.get("/raw")).status_code == 429


def test_invalid_configuration_fails_at_startup(limiter: Limiter) -> None:
    with pytest.raises(RateParseError):
        RateLimit(limiter, "often")
    with pytest.raises(ValueError, match="could never pass"):
        RateLimit(limiter, "5/minute", cost=6)


def test_by_ip_without_client_info() -> None:
    request = Request({"type": "http", "headers": [], "client": None})
    assert by_ip(request) == "ip:unknown"


def test_api_keys_are_not_stored_in_clear() -> None:
    request = Request({"type": "http", "headers": [(b"x-api-key", b"secret-value")]})
    key = by_header("X-API-Key")(request)
    assert isinstance(key, str)
    assert "secret-value" not in key
    assert key.startswith("x-api-key:")


def test_call_annotations_are_real_classes() -> None:
    # FastAPI 0.115.2-0.123.5 cannot resolve string annotations on a callable
    # instance, so request/response would become query parameters (422). Keep
    # them real classes: no `from __future__ import annotations` in the module.
    hints = RateLimit.__call__.__annotations__
    assert hints["request"] is Request
    assert hints["response"] is Response


def _cost_from_query(request: Request) -> int:
    return int(request.query_params["cost"])


def _cost_app(limiter: Limiter) -> FastAPI:
    app = FastAPI()

    @app.get("/c")
    async def endpoint(
        quota: RateLimitResult = Depends(RateLimit(limiter, "5/minute", cost=_cost_from_query)),  # noqa: B008
    ) -> dict[str, int]:
        return {"remaining": quota.remaining, "allowed": quota.allowed}

    return app


@pytest.mark.parametrize("cost", [6, 999999999, 0, -3])
async def test_invalid_request_cost_is_400_and_consumes_nothing(
    limiter: Limiter, cost: int
) -> None:
    async with client_for(_cost_app(limiter)) as client:
        bad = await client.get("/c", params={"cost": cost})
        assert bad.status_code == 400
        assert bad.json() == {"detail": "Invalid request cost"}
        assert "RateLimit" not in bad.headers
        assert "Retry-After" not in bad.headers
        ok = await client.get("/c", params={"cost": 5})
        assert ok.status_code == 200
        assert ok.json() == {"remaining": 0, "allowed": True}


async def test_invalid_request_cost_in_shadow_mode_passes_uncounted(clock: ManualClock) -> None:
    shadow = Limiter(MemoryBackend(clock=clock), shadow=True)
    async with client_for(_cost_app(shadow)) as client:
        response = await client.get("/c", params={"cost": 999})
        assert response.status_code == 200
        assert response.json() == {"remaining": 0, "allowed": False}  # would be a 400
        assert "RateLimit" not in response.headers


async def test_non_int_request_cost_is_a_type_error(limiter: Limiter) -> None:
    app = FastAPI()

    @app.get("/c", dependencies=[Depends(RateLimit(limiter, "5/minute", cost=lambda r: 1.5))])  # type: ignore[arg-type,return-value]
    async def endpoint() -> None: ...

    async with client_for(app) as client:
        with pytest.raises(TypeError):
            await client.get("/c")


async def test_head_shares_the_counter_of_get(limiter: Limiter) -> None:
    app = FastAPI()

    @app.api_route(
        "/", methods=["GET", "HEAD"], dependencies=[Depends(RateLimit(limiter, "1/minute"))]
    )
    async def root() -> str:
        return "ok"

    async with client_for(app) as client:
        assert (await client.get("/")).status_code == 200
        assert (await client.head("/")).status_code == 429


def test_invalid_options_fail_at_startup(limiter: Limiter) -> None:
    with pytest.raises(ValueError, match="headers must be"):
        RateLimit(limiter, "1/minute", headers="IETF")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="cost must be an int"):
        RateLimit(limiter, "1/minute", cost=1.5)  # type: ignore[arg-type]
