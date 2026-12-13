"""Shadow mode: the full algorithm runs, the verdict is recorded, nothing is blocked."""

import logging

import httpx
import pytest
from fastapi import Depends, FastAPI
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from throttlr import Limiter, ManualClock, MemoryBackend, RateLimitExceeded, RateLimitResult
from throttlr.integrations.fastapi import RateLimit
from throttlr.integrations.starlette import RateLimitMiddleware


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def shadow(clock: ManualClock) -> Limiter:
    return Limiter(MemoryBackend(clock=clock), shadow=True)


@pytest.fixture
def enforcing(clock: ManualClock) -> Limiter:
    return Limiter(MemoryBackend(clock=clock))


def client_for(app: object) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, client=("10.0.0.1", 1))  # type: ignore[arg-type]
    return httpx.AsyncClient(transport=transport, base_url="http://test")


class TestLimiter:
    def test_flag_and_repr(self, shadow: Limiter, enforcing: Limiter) -> None:
        assert shadow.shadow
        assert not enforcing.shadow
        assert "shadow=True" in repr(shadow)

    async def test_hit_records_the_would_be_verdict(self, shadow: Limiter) -> None:
        results = [await shadow.hit("u", "2/minute") for _ in range(3)]
        assert [r.allowed for r in results] == [True, True, False]
        assert all(r.shadow for r in results)
        assert results[2].retry_after == pytest.approx(30)

    async def test_enforcing_results_are_not_shadow(self, enforcing: Limiter) -> None:
        assert not (await enforcing.hit("u", "2/minute")).shadow

    async def test_counters_evolve_as_if_enforced(
        self, shadow: Limiter, enforcing: Limiter, clock: ManualClock
    ) -> None:
        # A would-be denial charges nothing, exactly like a real one, so the
        # shadow verdicts match what enforcement would decide, step by step.
        for step in range(40):
            cost = 1 + step % 3
            spec = "5/10s; 12/minute"
            seen = await shadow.hit("u", spec, cost=cost)
            real = await enforcing.hit("u", spec, cost=cost)
            assert (seen.allowed, seen.remaining, seen.rate) == (
                real.allowed,
                real.remaining,
                real.rate,
            )
            assert seen.retry_after == pytest.approx(real.retry_after)
            clock.advance(0.7)

    async def test_enforce_and_decorator_never_raise(self, shadow: Limiter) -> None:
        for _ in range(3):
            await shadow.enforce("u", "1/minute")
        assert not (await shadow.enforce("u", "1/minute")).allowed

        calls = 0

        @shadow.limit("1/minute")
        async def work() -> None:
            nonlocal calls
            calls += 1

        for _ in range(3):
            await work()
        assert calls == 3

    async def test_would_be_denials_are_logged(
        self, shadow: Limiter, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="throttlr.shadow"):
            await shadow.hit("user:42", "1/minute")
            assert caplog.records == []  # admissions are not logged
            await shadow.hit("user:42", "1/minute")
        [record] = caplog.records
        assert record.name == "throttlr.shadow"
        assert record.levelno == logging.WARNING
        assert "user:42" in record.getMessage()
        assert "rate=1/m " in record.getMessage()

    async def test_enforcing_denials_are_not_logged(
        self, enforcing: Limiter, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.DEBUG, logger="throttlr.shadow"):
            for _ in range(3):
                await enforcing.hit("u", "1/minute")
        assert caplog.records == []


class TestReservations:
    async def test_admitted_reservation_is_corrected_as_usual(self, shadow: Limiter) -> None:
        async with shadow.reserve("team", "100/minute", cost=40) as reservation:
            assert reservation.allowed
            assert reservation.result.shadow
            corrected = await reservation.commit(10)
        assert corrected.shadow
        assert corrected.remaining == 90

    async def test_would_be_denial_runs_the_body_and_charges_nothing(
        self, shadow: Limiter, caplog: pytest.LogCaptureFixture
    ) -> None:
        await shadow.hit("team", "100/minute", cost=90)
        with caplog.at_level(logging.WARNING, logger="throttlr.shadow"):
            async with shadow.reserve("team", "100/minute", cost=40) as reservation:
                assert not reservation.allowed
                assert await reservation.commit(70) is reservation.result
                assert await reservation.cancel() is reservation.result
        assert len(caplog.records) == 1
        # Enforcement would not have run the work, so nothing was charged.
        assert (await shadow.hit("team", "100/minute")).remaining == 9

    async def test_enforcing_denial_still_refuses_commit(self, enforcing: Limiter) -> None:
        await enforcing.hit("team", "100/minute", cost=90)
        reservation = await enforcing.reserve("team", "100/minute", cost=40)
        with pytest.raises(RuntimeError, match="denied"):
            await reservation.commit(10)
        with pytest.raises(RateLimitExceeded):
            async with enforcing.reserve("team", "100/minute", cost=40):
                pass  # pragma: no cover


class TestHttp:
    async def test_dependency_lets_everything_through_without_headers(
        self, shadow: Limiter
    ) -> None:
        app = FastAPI()
        seen: list[RateLimitResult] = []

        @app.get("/")
        async def root(
            quota: RateLimitResult = Depends(RateLimit(shadow, "1/minute")),  # noqa: B008
        ) -> str:
            seen.append(quota)
            return "ok"

        async with client_for(app) as client:
            responses = [await client.get("/") for _ in range(3)]
        assert [r.status_code for r in responses] == [200, 200, 200]
        assert all("RateLimit" not in r.headers for r in responses)
        assert [q.allowed for q in seen] == [True, False, False]

    async def test_middleware_lets_everything_through_without_headers(
        self, shadow: Limiter
    ) -> None:
        async def hello(request: Request) -> PlainTextResponse:
            return PlainTextResponse("hello")

        app = Starlette(routes=[Route("/", hello)])
        app.add_middleware(RateLimitMiddleware, limiter=shadow, rates="1/minute")
        async with client_for(app) as client:
            responses = [await client.get("/") for _ in range(3)]
        assert [r.text for r in responses] == ["hello"] * 3
        assert all("RateLimit" not in r.headers for r in responses)

    async def test_shadow_route_limit_keeps_the_enforced_global_headers(
        self, shadow: Limiter, enforcing: Limiter
    ) -> None:
        # Rolling out a new route limit in shadow under an enforced global one.
        app = FastAPI()

        @app.get("/", dependencies=[Depends(RateLimit(shadow, "1/minute"))])
        async def root() -> str:
            return "ok"

        app.add_middleware(RateLimitMiddleware, limiter=enforcing, rates="3/minute")
        async with client_for(app) as client:
            responses = [await client.get("/") for _ in range(4)]
        assert [r.status_code for r in responses] == [200, 200, 200, 429]
        assert responses[1].headers["RateLimit-Policy"] == '"3/m";q=3;w=60'
