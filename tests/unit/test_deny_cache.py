"""The local deny-cache."""

from collections.abc import Sequence

import pytest

from throttlr import (
    Algorithm,
    BackendError,
    CircuitBreaker,
    DenyCache,
    Limiter,
    LimitEvent,
    ManualClock,
    MemoryBackend,
    Rate,
    RateLimitExceeded,
    RateLimitResult,
)
from throttlr.backends import Check, Outcome

MINUTE = Rate(2, 60)
DAY = Rate(3, 86_400)


class CountingBackend:
    """A memory backend that counts its calls and can be switched off."""

    def __init__(self, clock: ManualClock) -> None:
        self.inner = MemoryBackend(clock=clock)
        self.calls = 0
        self.down = False

    def _call(self) -> None:
        self.calls += 1
        if self.down:
            raise BackendError("connection refused")

    async def apply(self, algorithm: Algorithm, checks: Sequence[Check], cost: int) -> Outcome:
        self._call()
        return await self.inner.apply(algorithm, checks, cost)

    async def adjust(
        self, algorithm: Algorithm, checks: Sequence[Check], delta: int, charged_at: float
    ) -> Outcome:
        self._call()
        return await self.inner.adjust(algorithm, checks, delta, charged_at)

    async def peek(self, algorithm: Algorithm, checks: Sequence[Check], cost: int) -> Outcome:
        self._call()
        return await self.inner.peek(algorithm, checks, cost)

    async def reset(self, keys: Sequence[str]) -> None:
        self._call()
        await self.inner.reset(keys)

    async def clear(self) -> None:
        await self.inner.clear()


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def backend(clock: ManualClock) -> CountingBackend:
    return CountingBackend(clock)


@pytest.fixture
def cache(clock: ManualClock) -> DenyCache:
    return DenyCache(clock=clock)


def denied(rate: Rate, retry_after: float, remaining: int = 0) -> RateLimitResult:
    return RateLimitResult(
        allowed=False,
        limit=rate.limit,
        remaining=remaining,
        reset_after=retry_after * 2,
        retry_after=retry_after,
        rate=rate,
    )


def allowed(rate: Rate) -> RateLimitResult:
    return RateLimitResult(allowed=True, limit=rate.limit, remaining=1, reset_after=1, rate=rate)


class TestDenyCache:
    def test_repeats_a_denial_until_retry_after(self, cache: DenyCache, clock: ManualClock) -> None:
        checks = [Check("a", MINUTE)]
        cache.store(checks, [denied(MINUTE, 30, remaining=1)], cost=2)
        clock.advance(10)
        result = cache.lookup(checks, 2)
        assert result is not None
        assert not result.allowed
        assert result.retry_after == pytest.approx(20)
        assert result.reset_after == pytest.approx(50)
        assert result.remaining == 1
        assert result.rate == MINUTE
        clock.advance(20)
        assert cache.lookup(checks, 2) is None
        assert len(cache) == 0  # dropped when read

    def test_smaller_costs_ask_the_backend(self, cache: DenyCache) -> None:
        checks = [Check("a", MINUTE)]
        cache.store(checks, [denied(MINUTE, 30)], cost=2)
        assert cache.lookup(checks, 1) is None
        assert cache.lookup(checks, 3) is not None

    def test_only_denied_rates_are_stored(self, cache: DenyCache) -> None:
        checks = [Check("a", MINUTE), Check("b", DAY)]
        cache.store(checks, [allowed(MINUTE), denied(DAY, 100)], cost=1)
        assert len(cache) == 1
        assert cache.lookup([Check("a", MINUTE)], 1) is None
        assert cache.lookup([Check("b", DAY)], 1) is not None

    def test_reports_the_longest_retry_after(self, cache: DenyCache) -> None:
        checks = [Check("a", MINUTE), Check("b", DAY)]
        cache.store(checks, [denied(MINUTE, 30), denied(DAY, 100)], cost=1)
        result = cache.lookup(checks, 1)
        assert result is not None
        assert result.rate == DAY

    def test_evicts_the_oldest_when_full(self, clock: ManualClock) -> None:
        cache = DenyCache(max_size=2, clock=clock)
        for key in "abc":
            cache.store([Check(key, MINUTE)], [denied(MINUTE, 30)], cost=1)
        assert len(cache) == 2
        assert cache.lookup([Check("a", MINUTE)], 1) is None
        assert cache.lookup([Check("c", MINUTE)], 1) is not None

    def test_storing_again_refreshes_the_age(self, clock: ManualClock) -> None:
        cache = DenyCache(max_size=2, clock=clock)
        for key in "aba":
            cache.store([Check(key, MINUTE)], [denied(MINUTE, 30)], cost=1)
        cache.store([Check("c", MINUTE)], [denied(MINUTE, 30)], cost=1)
        assert cache.lookup([Check("a", MINUTE)], 1) is not None
        assert cache.lookup([Check("b", MINUTE)], 1) is None

    def test_forget_and_clear(self, cache: DenyCache) -> None:
        cache.store([Check("a", MINUTE), Check("b", MINUTE)], [denied(MINUTE, 30)] * 2, cost=1)
        cache.forget([Check("a", MINUTE)])
        assert len(cache) == 1
        cache.clear()
        assert len(cache) == 0

    @pytest.mark.parametrize("size", [0, -1, True, 1.5])
    def test_invalid_size(self, size: object) -> None:
        with pytest.raises(ValueError, match="max_size"):
            DenyCache(max_size=size)  # type: ignore[arg-type]

    def test_repr(self) -> None:
        assert repr(DenyCache(max_size=5)) == "DenyCache(max_size=5, size=0)"
        assert DenyCache(max_size=5).max_size == 5


class TestLimiterWithDenyCache:
    def test_off_by_default(self) -> None:
        assert Limiter().deny_cache is None

    async def test_blocked_clients_skip_the_backend(
        self, backend: CountingBackend, cache: DenyCache, clock: ManualClock
    ) -> None:
        limiter = Limiter(backend, deny_cache=cache)
        for _ in range(3):
            await limiter.hit("k", MINUTE)
        assert backend.calls == 3  # the third was denied by the backend
        for _ in range(10):
            result = await limiter.hit("k", MINUTE)
            assert not result.allowed
        assert backend.calls == 3
        clock.advance(result.retry_after)
        assert (await limiter.hit("k", MINUTE)).allowed
        assert backend.calls == 4

    async def test_other_keys_are_unaffected(
        self, backend: CountingBackend, cache: DenyCache
    ) -> None:
        limiter = Limiter(backend, deny_cache=cache)
        for _ in range(3):
            await limiter.hit("blocked", MINUTE)
        assert (await limiter.hit("other", MINUTE)).allowed

    async def test_a_denied_rate_blocks_every_limit_that_includes_it(
        self, backend: CountingBackend, cache: DenyCache
    ) -> None:
        limiter = Limiter(backend, deny_cache=cache)
        for _ in range(4):
            await limiter.hit("k", Rate(100, 1), DAY)  # the daily rate runs out
        calls = backend.calls
        assert not (await limiter.hit("k", DAY)).allowed
        assert not (await limiter.hit("k", Rate(50, 1), DAY)).allowed
        assert backend.calls == calls
        # A limit without the denied rate still asks the backend.
        assert (await limiter.hit("k", Rate(100, 1))).allowed
        assert backend.calls == calls + 1

    async def test_enforce_raises(self, backend: CountingBackend, cache: DenyCache) -> None:
        limiter = Limiter(backend, deny_cache=cache)
        for _ in range(3):
            await limiter.hit("k", MINUTE)
        with pytest.raises(RateLimitExceeded) as info:
            await limiter.enforce("k", MINUTE)
        assert info.value.result.retry_after > 0

    async def test_hooks_see_cached_denials(
        self, backend: CountingBackend, cache: DenyCache
    ) -> None:
        events: list[LimitEvent] = []
        limiter = Limiter(backend, deny_cache=cache, hooks=[events.append])
        for _ in range(4):
            await limiter.hit("k", MINUTE)
        assert [e.cached for e in events] == [False, False, False, True]
        assert events[-1].duration == 0.0
        assert events[-1].outcome == "denied"

    async def test_shadow_mode(self, backend: CountingBackend, cache: DenyCache) -> None:
        limiter = Limiter(backend, deny_cache=cache, shadow=True)
        for _ in range(3):
            await limiter.enforce("k", MINUTE)
        result = await limiter.enforce("k", MINUTE)  # cached, still never raises
        assert backend.calls == 3
        assert result.shadow
        assert not result.allowed

    async def test_refund_clears_the_entry(
        self, backend: CountingBackend, cache: DenyCache
    ) -> None:
        limiter = Limiter(backend, deny_cache=cache)
        reservation = await limiter.reserve("k", MINUTE, cost=2)
        assert not (await limiter.hit("k", MINUTE)).allowed
        assert len(cache) == 1
        await reservation.cancel()
        assert len(cache) == 0
        assert (await limiter.hit("k", MINUTE)).allowed

    async def test_reservations_use_the_cache(
        self, backend: CountingBackend, cache: DenyCache
    ) -> None:
        limiter = Limiter(backend, deny_cache=cache)
        for _ in range(3):
            await limiter.hit("k", MINUTE)
        calls = backend.calls
        reservation = await limiter.reserve("k", MINUTE, cost=1)
        assert not reservation.allowed
        assert backend.calls == calls

    async def test_blocked_clients_stay_blocked_during_an_outage(
        self, backend: CountingBackend, cache: DenyCache, clock: ManualClock
    ) -> None:
        breaker = CircuitBreaker(clock=clock)
        limiter = Limiter(backend, deny_cache=cache, on_backend_error="allow", breaker=breaker)
        for _ in range(3):
            await limiter.hit("k", MINUTE)
        backend.down = True
        result = await limiter.hit("k", MINUTE)
        assert not result.allowed
        assert not result.degraded
        # Unknown clients fail open as configured.
        assert (await limiter.hit("other", MINUTE)).degraded

    async def test_degraded_denials_are_not_cached(
        self, backend: CountingBackend, cache: DenyCache
    ) -> None:
        limiter = Limiter(backend, deny_cache=cache, on_backend_error="deny")
        backend.down = True
        assert (await limiter.hit("k", MINUTE)).degraded
        assert len(cache) == 0
