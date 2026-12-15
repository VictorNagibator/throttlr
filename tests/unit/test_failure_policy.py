"""Failure policy (on_backend_error) and the circuit breaker."""

import asyncio
import logging
from collections.abc import Sequence

import httpx
import pytest
from fastapi import Depends, FastAPI
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from throttlr import (
    Algorithm,
    BackendError,
    CircuitBreaker,
    CircuitOpenError,
    Limiter,
    ManualClock,
    MemoryBackend,
    RateLimitExceeded,
    RateLimitResult,
)
from throttlr.backends import Check, Outcome
from throttlr.integrations.fastapi import RateLimit
from throttlr.integrations.starlette import RateLimitMiddleware


class FlakyBackend:
    """A memory backend that can be switched off, counting the calls it receives."""

    def __init__(self, clock: ManualClock) -> None:
        self.inner = MemoryBackend(clock=clock)
        self.down = False
        self.calls = 0

    def _check(self) -> None:
        self.calls += 1
        if self.down:
            raise BackendError("connection refused")

    async def apply(self, algorithm: Algorithm, checks: Sequence[Check], cost: int) -> Outcome:
        self._check()
        return await self.inner.apply(algorithm, checks, cost)

    async def adjust(
        self, algorithm: Algorithm, checks: Sequence[Check], delta: int, charged_at: float
    ) -> Outcome:
        self._check()
        return await self.inner.adjust(algorithm, checks, delta, charged_at)

    async def peek(self, algorithm: Algorithm, checks: Sequence[Check], cost: int) -> Outcome:
        self._check()
        return await self.inner.peek(algorithm, checks, cost)

    async def reset(self, keys: Sequence[str]) -> None:
        self._check()
        await self.inner.reset(keys)

    async def clear(self) -> None:
        await self.inner.clear()


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def backend(clock: ManualClock) -> FlakyBackend:
    return FlakyBackend(clock)


@pytest.fixture
def breaker(clock: ManualClock) -> CircuitBreaker:
    return CircuitBreaker(failure_threshold=3, recovery_timeout=10.0, clock=clock)


def make(backend: FlakyBackend, breaker: CircuitBreaker, policy: str, **kwargs: bool) -> Limiter:
    return Limiter(backend, breaker=breaker, on_backend_error=policy, **kwargs)  # type: ignore[arg-type]


def state(breaker: CircuitBreaker) -> str:
    """Read the state afresh: mypy would narrow ``breaker.state`` across awaits."""
    return breaker.state


async def fail() -> None:
    raise BackendError("boom")


async def succeed() -> str:
    return "ok"


class TestCircuitBreaker:
    async def test_opens_after_consecutive_failures(self, breaker: CircuitBreaker) -> None:
        for _ in range(2):
            with pytest.raises(BackendError):
                await breaker.call(fail)
        assert state(breaker) == "closed"
        with pytest.raises(BackendError):
            await breaker.call(fail)
        assert state(breaker) == "open"

    async def test_success_resets_the_count(self, breaker: CircuitBreaker) -> None:
        for _ in range(5):
            with pytest.raises(BackendError):
                await breaker.call(fail)
            with pytest.raises(BackendError):
                await breaker.call(fail)
            assert await breaker.call(succeed) == "ok"
        assert state(breaker) == "closed"

    async def test_open_circuit_does_not_call(
        self, breaker: CircuitBreaker, clock: ManualClock
    ) -> None:
        for _ in range(3):
            with pytest.raises(BackendError):
                await breaker.call(fail)
        clock.advance(4)
        called = False

        async def op() -> None:
            nonlocal called
            called = True

        with pytest.raises(CircuitOpenError) as info:
            await breaker.call(op)
        assert not called
        assert info.value.retry_after == pytest.approx(6)
        assert breaker.retry_after == pytest.approx(6)

    async def test_probe_success_closes(self, breaker: CircuitBreaker, clock: ManualClock) -> None:
        for _ in range(3):
            with pytest.raises(BackendError):
                await breaker.call(fail)
        clock.advance(10)
        assert await breaker.call(succeed) == "ok"
        assert state(breaker) == "closed"
        # The count starts over.
        for _ in range(2):
            with pytest.raises(BackendError):
                await breaker.call(fail)
        assert state(breaker) == "closed"

    async def test_probe_failure_reopens_for_a_full_cooldown(
        self, breaker: CircuitBreaker, clock: ManualClock
    ) -> None:
        for _ in range(3):
            with pytest.raises(BackendError):
                await breaker.call(fail)
        clock.advance(15)
        with pytest.raises(BackendError) as info:
            await breaker.call(fail)
        assert not isinstance(info.value, CircuitOpenError)
        assert state(breaker) == "open"
        assert breaker.retry_after == pytest.approx(10)
        clock.advance(9.9)
        with pytest.raises(CircuitOpenError):
            await breaker.call(succeed)

    async def test_only_one_probe_at_a_time(
        self, breaker: CircuitBreaker, clock: ManualClock
    ) -> None:
        for _ in range(3):
            with pytest.raises(BackendError):
                await breaker.call(fail)
        clock.advance(10)
        release = asyncio.Event()

        async def slow() -> str:
            await release.wait()
            return "probe"

        probe = asyncio.create_task(breaker.call(slow))
        await asyncio.sleep(0)
        assert state(breaker) == "half_open"
        with pytest.raises(CircuitOpenError):
            await breaker.call(succeed)
        release.set()
        assert await probe == "probe"
        assert state(breaker) == "closed"

    async def test_cancelled_probe_lets_the_next_call_probe(
        self, breaker: CircuitBreaker, clock: ManualClock
    ) -> None:
        for _ in range(3):
            with pytest.raises(BackendError):
                await breaker.call(fail)
        clock.advance(10)
        probe = asyncio.create_task(breaker.call(asyncio.Event().wait))
        await asyncio.sleep(0)
        probe.cancel()
        with pytest.raises(asyncio.CancelledError):
            await probe
        assert state(breaker) == "open"
        assert await breaker.call(succeed) == "ok"
        assert state(breaker) == "closed"

    async def test_other_exceptions_are_not_failures(self, breaker: CircuitBreaker) -> None:
        async def bug() -> None:
            raise ValueError("bug")

        for _ in range(5):
            with pytest.raises(ValueError, match="bug"):
                await breaker.call(bug)
        assert state(breaker) == "closed"

    async def test_late_failure_of_a_call_started_before_opening(
        self, breaker: CircuitBreaker, clock: ManualClock
    ) -> None:
        release = asyncio.Event()

        async def slow_fail() -> None:
            await release.wait()
            raise BackendError("late")

        late = asyncio.create_task(breaker.call(slow_fail))
        await asyncio.sleep(0)
        for _ in range(3):
            with pytest.raises(BackendError):
                await breaker.call(fail)
        clock.advance(5)
        release.set()
        with pytest.raises(BackendError):
            await late
        # It does not restart the cooldown.
        assert breaker.retry_after == pytest.approx(5)

    async def test_reset(self, breaker: CircuitBreaker) -> None:
        for _ in range(3):
            with pytest.raises(BackendError):
                await breaker.call(fail)
        breaker.reset()
        assert state(breaker) == "closed"
        assert await breaker.call(succeed) == "ok"

    def test_retry_after_when_closed_is_a_full_cooldown(self, breaker: CircuitBreaker) -> None:
        assert breaker.retry_after == 10

    @pytest.mark.parametrize(
        ("kwargs", "error"),
        [
            ({"failure_threshold": 0}, ValueError),
            ({"failure_threshold": 1.5}, TypeError),
            ({"failure_threshold": True}, TypeError),
            ({"recovery_timeout": 0}, ValueError),
            ({"recovery_timeout": float("nan")}, ValueError),
        ],
    )
    def test_invalid_arguments(self, kwargs: dict[str, object], error: type[Exception]) -> None:
        with pytest.raises(error):
            CircuitBreaker(**kwargs)  # type: ignore[arg-type]

    def test_repr_and_properties(self, breaker: CircuitBreaker) -> None:
        assert breaker.failure_threshold == 3
        assert breaker.recovery_timeout == 10.0
        assert "state='closed'" in repr(breaker)

    async def test_transitions_are_logged(
        self, breaker: CircuitBreaker, clock: ManualClock, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO, logger="throttlr.failure")
        for _ in range(3):
            with pytest.raises(BackendError):
                await breaker.call(fail)
        clock.advance(10)
        with pytest.raises(BackendError):
            await breaker.call(fail)
        clock.advance(10)
        await breaker.call(succeed)
        messages = [r.getMessage() for r in caplog.records]
        assert any("circuit opened" in m for m in messages)
        assert any("circuit reopened" in m for m in messages)
        assert any("half-open" in m for m in messages)
        assert any("circuit closed" in m for m in messages)


class TestPolicy:
    def test_default_is_raise_with_a_breaker(self) -> None:
        limiter = Limiter()
        assert limiter.on_backend_error == "raise"
        assert isinstance(limiter.breaker, CircuitBreaker)
        assert "on_backend_error='raise'" in repr(limiter)

    def test_invalid_policy(self) -> None:
        with pytest.raises(ValueError, match="on_backend_error"):
            Limiter(on_backend_error="ignore")  # type: ignore[arg-type]

    async def test_raise_propagates(self, backend: FlakyBackend, breaker: CircuitBreaker) -> None:
        limiter = make(backend, breaker, "raise")
        backend.down = True
        with pytest.raises(BackendError, match="connection refused"):
            await limiter.hit("u", "5/minute")

    async def test_raise_fails_fast_once_open(
        self, backend: FlakyBackend, breaker: CircuitBreaker
    ) -> None:
        limiter = make(backend, breaker, "raise")
        backend.down = True
        for _ in range(3):
            with pytest.raises(BackendError):
                await limiter.hit("u", "5/minute")
        with pytest.raises(CircuitOpenError):
            await limiter.hit("u", "5/minute")
        assert backend.calls == 3

    async def test_allow(self, backend: FlakyBackend, breaker: CircuitBreaker) -> None:
        limiter = make(backend, breaker, "allow")
        backend.down = True
        result = await limiter.hit("u", "10/s; 5/minute")
        assert result == RateLimitResult(
            allowed=True,
            limit=5,
            remaining=0,
            reset_after=0.0,
            degraded=True,
            rate=result.rate,
        )
        assert str(result.rate) == "5/m"
        assert (await limiter.enforce("u", "5/minute")).degraded

    async def test_deny(
        self, backend: FlakyBackend, breaker: CircuitBreaker, clock: ManualClock
    ) -> None:
        limiter = make(backend, breaker, "deny")
        backend.down = True
        result = await limiter.hit("u", "5/minute")
        assert not result.allowed
        assert result.degraded
        # The circuit is not open yet: a full cooldown.
        assert result.retry_after == pytest.approx(10)
        await limiter.hit("u", "5/minute")
        await limiter.hit("u", "5/minute")
        clock.advance(3)
        with pytest.raises(RateLimitExceeded) as info:
            await limiter.enforce("u", "5/minute")
        # Open: the rest of the cooldown.
        assert info.value.result.retry_after == pytest.approx(7)

    async def test_recovery(
        self, backend: FlakyBackend, breaker: CircuitBreaker, clock: ManualClock
    ) -> None:
        limiter = make(backend, breaker, "allow")
        backend.down = True
        for _ in range(10):
            assert (await limiter.hit("u", "5/minute")).degraded
        assert backend.calls == 3
        backend.down = False
        clock.advance(10)
        result = await limiter.hit("u", "5/minute")
        assert not result.degraded
        assert result.remaining == 4
        assert state(breaker) == "closed"

    async def test_healthy_results_are_not_degraded(
        self, backend: FlakyBackend, breaker: CircuitBreaker
    ) -> None:
        assert not (await make(backend, breaker, "allow").hit("u", "5/minute")).degraded

    async def test_other_errors_are_not_absorbed(self, breaker: CircuitBreaker) -> None:
        class Broken(MemoryBackend):
            async def apply(
                self, algorithm: Algorithm, checks: Sequence[Check], cost: int
            ) -> Outcome:
                raise RuntimeError("bug")

        limiter = Limiter(Broken(), breaker=breaker, on_backend_error="allow")
        with pytest.raises(RuntimeError, match="bug"):
            await limiter.hit("u", "5/minute")

    async def test_shared_breaker(self, backend: FlakyBackend, breaker: CircuitBreaker) -> None:
        api = make(backend, breaker, "allow")
        login = make(backend, breaker, "deny")
        backend.down = True
        for _ in range(3):
            await api.hit("u", "5/minute")
        assert state(breaker) == "open"
        result = await login.hit("u", "5/minute")
        assert not result.allowed
        assert backend.calls == 3

    async def test_real_failures_are_logged_short_circuits_are_not(
        self, backend: FlakyBackend, breaker: CircuitBreaker, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.WARNING, logger="throttlr.failure")
        limiter = make(backend, breaker, "deny")
        backend.down = True
        for _ in range(10):
            await limiter.hit("user:1", "5/minute")
        absorbed = [r for r in caplog.records if "failing closed" in r.getMessage()]
        assert len(absorbed) == 3
        assert "'user:1'" in absorbed[0].getMessage()
        assert absorbed[0].exc_info is not None


class TestShadow:
    async def test_deny_does_not_block_a_shadow_limiter(
        self, backend: FlakyBackend, breaker: CircuitBreaker
    ) -> None:
        limiter = make(backend, breaker, "deny", shadow=True)
        backend.down = True
        result = await limiter.enforce("u", "5/minute")
        assert result.shadow
        assert result.degraded
        assert not result.allowed

    async def test_raise_still_raises(self, backend: FlakyBackend, breaker: CircuitBreaker) -> None:
        limiter = make(backend, breaker, "raise", shadow=True)
        backend.down = True
        with pytest.raises(BackendError):
            await limiter.hit("u", "5/minute")


class TestReservations:
    async def test_fail_open_charges_nothing_and_commit_is_a_no_op(
        self, backend: FlakyBackend, breaker: CircuitBreaker
    ) -> None:
        limiter = make(backend, breaker, "allow")
        backend.down = True
        async with limiter.reserve("team", "100/minute", cost=40) as reservation:
            assert reservation.result.degraded
            assert reservation.settled
            backend.down = False
            assert await reservation.commit(70) is reservation.result
            assert await reservation.cancel() is reservation.result
        assert "degraded" in repr(reservation)
        assert (await limiter.hit("team", "100/minute")).remaining == 99

    async def test_fail_closed_denies(self, backend: FlakyBackend, breaker: CircuitBreaker) -> None:
        limiter = make(backend, breaker, "deny")
        backend.down = True
        with pytest.raises(RateLimitExceeded) as info:
            async with limiter.reserve("team", "100/minute", cost=40):
                pytest.fail("the body must not run")
        assert info.value.result.degraded
        reservation = await limiter.reserve("team", "100/minute", cost=40)
        with pytest.raises(RuntimeError, match="denied"):
            await reservation.commit(10)

    async def test_failed_commit_raises_whatever_the_policy(
        self, backend: FlakyBackend, breaker: CircuitBreaker
    ) -> None:
        limiter = make(backend, breaker, "allow")
        reservation = await limiter.reserve("team", "100/minute", cost=40)
        backend.down = True
        with pytest.raises(BackendError):
            await reservation.commit(10)
        assert not reservation.settled
        backend.down = False
        result = await reservation.commit(10)
        assert result.remaining == 90

    async def test_commit_goes_through_the_breaker(
        self, backend: FlakyBackend, breaker: CircuitBreaker
    ) -> None:
        limiter = make(backend, breaker, "allow")
        reservation = await limiter.reserve("team", "100/minute", cost=40)
        backend.down = True
        for _ in range(3):
            await limiter.hit("other", "5/minute")
        with pytest.raises(CircuitOpenError):
            await reservation.commit(10)
        assert not reservation.settled


def client_for(app: object) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, client=("10.0.0.1", 1))  # type: ignore[arg-type]
    return httpx.AsyncClient(transport=transport, base_url="http://test")


def by_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


class TestIntegrations:
    @pytest.mark.parametrize(("policy", "status"), [("allow", 200), ("deny", 429)])
    async def test_fastapi_sends_no_quota_headers(
        self, backend: FlakyBackend, breaker: CircuitBreaker, policy: str, status: int
    ) -> None:
        limiter = make(backend, breaker, policy)
        app = FastAPI()

        @app.get("/", dependencies=[Depends(RateLimit(limiter, "5/minute", key=by_ip))])
        async def index() -> str:
            return "ok"

        backend.down = True
        async with client_for(app) as client:
            response = await client.get("/")
        assert response.status_code == status
        assert "RateLimit" not in response.headers
        assert "RateLimit-Policy" not in response.headers
        assert ("Retry-After" in response.headers) == (status == 429)
        if status == 429:
            assert response.headers["Retry-After"] == "10"

    @pytest.mark.parametrize(("policy", "status"), [("allow", 200), ("deny", 429)])
    async def test_starlette_sends_no_quota_headers(
        self, backend: FlakyBackend, breaker: CircuitBreaker, policy: str, status: int
    ) -> None:
        async def index(request: Request) -> PlainTextResponse:
            return PlainTextResponse("ok")

        app = RateLimitMiddleware(
            Starlette(routes=[Route("/", index)]),
            limiter=make(backend, breaker, policy),
            rates="5/minute",
            key=by_ip,
        )
        backend.down = True
        async with client_for(app) as client:
            response = await client.get("/")
        assert response.status_code == status
        assert "RateLimit" not in response.headers
        assert ("Retry-After" in response.headers) == (status == 429)
