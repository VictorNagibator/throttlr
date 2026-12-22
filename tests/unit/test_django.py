import asyncio
import json
from collections.abc import Iterator

import django
import pytest
from django.conf import settings

if not settings.configured:
    settings.configure(
        DEBUG=False,
        SECRET_KEY="test",
        ALLOWED_HOSTS=["*"],
        ROOT_URLCONF=__name__,
        MIDDLEWARE=[],
        INSTALLED_APPS=[],
    )
    django.setup()

from django.core.exceptions import ImproperlyConfigured
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.test import Client, RequestFactory, override_settings
from django.urls import path, re_path
from django.views import View

from throttlr import Limiter, ManualClock, MemoryBackend, RateLimitResult, SyncLimiter
from throttlr.integrations.django import (
    RateLimitMiddleware,
    by_header,
    by_ip,
    by_network,
    rate_limit,
)

CLOCK = ManualClock()
LIMITER = SyncLimiter(Limiter(MemoryBackend(clock=CLOCK)))
MIDDLEWARE = ["throttlr.integrations.django.RateLimitMiddleware"]


@rate_limit(LIMITER, "1/minute")
def limited(request: HttpRequest, pk: int = 0) -> HttpResponse:
    return HttpResponse(str(pk))


@rate_limit(LIMITER, "5/minute", headers="legacy")
def quota(request: HttpRequest) -> JsonResponse:
    result: RateLimitResult = request.rate_limit  # type: ignore[attr-defined]
    return JsonResponse({"remaining": result.remaining})


@rate_limit(LIMITER, "1/minute")
async def limited_async(request: HttpRequest) -> HttpResponse:
    return HttpResponse("async")


class AsyncView(View):
    async def get(self, request: HttpRequest) -> HttpResponse:
        return HttpResponse("async class")


async def async_predicate(request: HttpRequest) -> bool:
    return False


class AsyncPredicate:
    async def __call__(self, request: HttpRequest) -> bool:
        return False


def plain(request: HttpRequest) -> HttpResponse:
    return HttpResponse("plain")


urlpatterns = [
    path("items/<int:pk>/", limited),
    path("quota/", quota),
    path("async/", limited_async),
    path("async-class/", rate_limit(LIMITER, "1/minute")(AsyncView.as_view())),
    path("plain/", plain),
    path("health/", plain),
]


class CatchAll:
    """A URLconf whose only pattern is empty and matches every URL."""

    urlpatterns = [re_path("", limited)]  # noqa: RUF012


@pytest.fixture(autouse=True)
def fresh_state() -> Iterator[None]:
    yield
    asyncio.run(LIMITER.limiter.backend.clear())
    CLOCK.advance(3600)


def client(ip: str = "10.0.0.1") -> Client:
    return Client(REMOTE_ADDR=ip)


class TestDecorator:
    def test_denies_with_429_and_headers(self) -> None:
        c = client()
        ok = c.get("/items/1/")
        assert ok.status_code == 200
        assert ok.headers["RateLimit"] == '"1/m";r=0;t=60'
        denied = c.get("/items/1/")
        assert denied.status_code == 429
        assert denied.json() == {"detail": "Too Many Requests"}
        assert denied.headers["Retry-After"] == "60"
        CLOCK.advance(60)
        assert c.get("/items/1/").status_code == 200

    def test_the_route_pattern_is_shared_and_clients_are_separate(self) -> None:
        assert client("1.1.1.1").get("/items/1/").status_code == 200
        assert client("1.1.1.1").get("/items/2/").status_code == 429
        assert client("2.2.2.2").get("/items/2/").status_code == 200

    def test_the_method_does_not_give_a_fresh_quota(self) -> None:
        c = client()
        assert c.get("/items/1/").status_code == 200
        assert c.head("/items/1/").status_code == 429
        assert c.generic("FOO", "/items/1/").status_code == 200
        assert c.generic("BAR", "/items/1/").status_code == 429

    def test_an_empty_pattern_does_not_key_by_url(self) -> None:
        with override_settings(ROOT_URLCONF=CatchAll):
            c = client()
            assert c.get("/a").status_code == 200
            assert c.get("/b").status_code == 429

    def test_the_view_sees_the_decision(self) -> None:
        response = client().get("/quota/")
        assert response.json() == {"remaining": 4}
        assert response.headers["X-RateLimit-Remaining"] == "4"

    def test_async_views(self) -> None:
        c = client()
        assert c.get("/async/").content == b"async"
        assert c.get("/async/").status_code == 429

    def test_async_class_based_views(self) -> None:
        c = client()
        assert c.get("/async-class/").content == b"async class"
        assert c.get("/async-class/").status_code == 429

    def test_shared_counter_without_per_route(self) -> None:
        @rate_limit(LIMITER, "1/minute", per_route=False)
        def a(request: HttpRequest) -> HttpResponse:
            return HttpResponse("a")

        factory = RequestFactory()
        assert a(factory.get("/a")).status_code == 200
        assert a(factory.post("/b")).status_code == 429

    def test_shadow_mode_never_blocks(self) -> None:
        shadow = SyncLimiter(Limiter(MemoryBackend(clock=CLOCK), shadow=True))

        @rate_limit(shadow, "1/minute", cost=lambda request: 1)
        def view(request: HttpRequest) -> HttpResponse:
            return HttpResponse("ok")

        for _ in range(3):
            response = view(RequestFactory().get("/"))
            assert response.status_code == 200
            assert "RateLimit" not in response.headers

    def test_configuration_errors(self) -> None:
        with pytest.raises(TypeError, match="SyncLimiter"):
            rate_limit(Limiter(), "1/minute")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="could never pass"):
            rate_limit(LIMITER, "1/minute", cost=2)


class TestMiddleware:
    def test_limits_every_request_except_exempt_ones(self) -> None:
        config = {
            "LIMITER": LIMITER,
            "RATES": "2/minute",
            "KEY": "throttlr.integrations.django.by_ip",
            "EXEMPT": lambda request: request.path == "/health/",
        }
        with override_settings(MIDDLEWARE=MIDDLEWARE, THROTTLR=config):
            c = client()
            assert c.get("/plain/").headers["RateLimit"] == '"2/m";r=1;t=30'
            assert c.get("/missing/").status_code == 404  # still counted
            assert c.get("/plain/").status_code == 429
            health = c.get("/health/")
            assert health.status_code == 200
            assert "RateLimit" not in health.headers

    def test_the_view_limit_keeps_its_headers(self) -> None:
        config = {"LIMITER": LIMITER, "RATES": "100/minute"}
        with override_settings(MIDDLEWARE=MIDDLEWARE, THROTTLR=config):
            response = client().get("/quota/")
        assert response.headers["X-RateLimit-Remaining"] == "4"
        assert response.headers["RateLimit"] == '"100/m";r=99;t=1'

    def test_an_awaitable_exempt_verdict_is_an_error(self) -> None:
        config = {
            "LIMITER": LIMITER,
            "RATES": "1/s",
            "EXEMPT": lambda request: async_predicate(request),
        }
        with override_settings(THROTTLR=config):
            middleware = RateLimitMiddleware(plain)
            with pytest.raises(TypeError, match="awaitable"):
                middleware(RequestFactory().get("/"))

    @pytest.mark.parametrize(
        ("config", "message"),
        [
            ({}, "LIMITER"),
            ({"LIMITER": LIMITER}, "RATES"),
            ({"LIMITER": Limiter(), "RATES": "1/s"}, "SyncLimiter"),
            ({"LIMITER": LIMITER, "RATES": "1/s", "COST": 2}, "could never pass"),
            ({"LIMITER": LIMITER, "RATES": "1/s", "EXEMPT": async_predicate}, "async"),
            ({"LIMITER": LIMITER, "RATES": "1/s", "EXEMPT": AsyncPredicate()}, "async"),
            ({"LIMITER": LIMITER, "RATES": "1/s", "HEADERS": "IETF"}, "headers must be"),
            ({"LIMITER": LIMITER, "RATES": "1/s", "COST": 1.5}, "cost must be an int"),
        ],
    )
    def test_configuration_errors(self, config: dict[str, object], message: str) -> None:
        with (
            override_settings(THROTTLR=config),
            pytest.raises(ImproperlyConfigured, match=message),
        ):
            RateLimitMiddleware(plain)


class TestKeys:
    def test_by_ip(self) -> None:
        factory = RequestFactory()
        assert by_ip(factory.get("/", REMOTE_ADDR="203.0.113.7")) == "ip:203.0.113.7"
        assert by_ip(factory.get("/", REMOTE_ADDR="2001:db8::1")) == "ip:2001:db8::/64"

    def test_by_network(self) -> None:
        request = RequestFactory().get("/", REMOTE_ADDR="203.0.113.7")
        assert by_network(ipv4_prefix=24)(request) == "ip:203.0.113.0/24"

    def test_by_header_hashes_and_falls_back(self) -> None:
        key = by_header("X-API-Key")
        hashed = key(RequestFactory().get("/", HTTP_X_API_KEY="secret"))
        assert hashed.startswith("x-api-key:")
        assert "secret" not in hashed
        assert key(RequestFactory().get("/", REMOTE_ADDR="1.2.3.4")) == "ip:1.2.3.4"


def _cost_from_query(request: HttpRequest) -> int:
    return int(request.GET["cost"])


class TestInvalidRequestCost:
    @pytest.mark.parametrize("cost", [6, 999999999, 0, -3])
    def test_400_and_nothing_consumed(self, cost: int) -> None:
        limiter = SyncLimiter(Limiter(MemoryBackend(clock=ManualClock())))

        @rate_limit(limiter, "5/minute", cost=_cost_from_query)
        def view(request: HttpRequest) -> HttpResponse:
            return HttpResponse("ok")

        factory = RequestFactory()
        bad = view(factory.get("/", {"cost": cost}))
        assert bad.status_code == 400
        assert json.loads(bad.content) == {"detail": "Invalid request cost"}
        assert "RateLimit" not in bad.headers
        assert "Retry-After" not in bad.headers
        assert view(factory.get("/", {"cost": 5})).status_code == 200

    def test_shadow_mode_passes_uncounted(self) -> None:
        shadow = SyncLimiter(Limiter(MemoryBackend(clock=ManualClock()), shadow=True))

        @rate_limit(shadow, "5/minute", cost=_cost_from_query)
        def view(request: HttpRequest) -> HttpResponse:
            return HttpResponse(repr(request.rate_limit))  # type: ignore[attr-defined]

        response = view(RequestFactory().get("/", {"cost": 999}))
        assert response.status_code == 200
        assert response.content == b"None"
        assert "RateLimit" not in response.headers

    def test_non_int_cost_is_a_type_error(self) -> None:
        limiter = SyncLimiter(Limiter(MemoryBackend(clock=ManualClock())))

        @rate_limit(limiter, "5/minute", cost=lambda request: "3")  # type: ignore[arg-type,return-value]
        def view(request: HttpRequest) -> HttpResponse:
            return HttpResponse("ok")

        with pytest.raises(TypeError):
            view(RequestFactory().get("/"))
