"""Limiter.peek (look without consuming) and Limiter.reset (start a key over)."""

from collections.abc import Sequence

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from throttlr import (
    GCRA,
    BackendError,
    CircuitBreaker,
    CircuitOpenError,
    DenyCache,
    FixedWindow,
    Limiter,
    ManualClock,
    MemoryBackend,
    Rate,
    SlidingLog,
    SlidingWindow,
    TokenBucket,
)
from throttlr.algorithms import Algorithm
from throttlr.backends import Check, Outcome

ALGORITHMS = [TokenBucket(), GCRA(), FixedWindow(), SlidingWindow(), SlidingLog()]


class Switchable(MemoryBackend):
    """A memory backend that can be switched off."""

    def __init__(self, clock: ManualClock) -> None:
        super().__init__(clock=clock)
        self.down = False

    def _check(self) -> None:
        if self.down:
            raise BackendError("connection refused")

    async def peek(self, algorithm: Algorithm, checks: Sequence[Check], cost: int) -> Outcome:
        self._check()
        return await super().peek(algorithm, checks, cost)

    async def reset(self, keys: Sequence[str]) -> None:
        self._check()
        await super().reset(keys)


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def limiter(clock: ManualClock) -> Limiter:
    return Limiter(MemoryBackend(clock=clock))


class TestPeek:
    async def test_a_fresh_limit_is_full(self, limiter: Limiter) -> None:
        result = await limiter.peek("user:1", "10/minute")
        assert (result.allowed, result.remaining, result.limit) == (True, 10, 10)
        assert result.reset_after == 0
        assert result.retry_after == 0

    async def test_peeking_consumes_nothing(self, limiter: Limiter) -> None:
        for _ in range(5):
            await limiter.peek("user:1", "2/minute")
        assert (await limiter.hit("user:1", "2/minute")).remaining == 1
        assert (await limiter.peek("user:1", "2/minute")).remaining == 1

    async def test_an_exhausted_limit(self, limiter: Limiter) -> None:
        await limiter.hit("user:1", "2/minute", cost=2)
        result = await limiter.peek("user:1", "2/minute")
        assert not result.allowed
        assert result.remaining == 0
        assert result.retry_after == pytest.approx(30)

    async def test_cost_is_judged_against_what_is_left(self, limiter: Limiter) -> None:
        await limiter.hit("team:1", "10/minute", cost=7)
        assert (await limiter.peek("team:1", "10/minute", cost=3)).allowed
        result = await limiter.peek("team:1", "10/minute", cost=4)
        assert not result.allowed
        assert result.remaining == 3

    async def test_compound_limits_report_the_binding_rate(self, limiter: Limiter) -> None:
        await limiter.hit("user:1", "10/second; 3/minute", cost=2)
        result = await limiter.peek("user:1", "10/second; 3/minute")
        assert result.rate == Rate.parse("3/minute")
        assert result.remaining == 1

    async def test_arguments_are_validated_like_hit(self, limiter: Limiter) -> None:
        with pytest.raises(ValueError, match="could never pass"):
            await limiter.peek("user:1", "5/minute", cost=6)
        with pytest.raises(TypeError):
            await limiter.peek(42, "5/minute")  # type: ignore[arg-type]

    async def test_shadow_results_are_marked(self, clock: ManualClock) -> None:
        limiter = Limiter(MemoryBackend(clock=clock), shadow=True)
        assert (await limiter.peek("user:1", "1/minute")).shadow

    @pytest.mark.parametrize("algorithm", ALGORITHMS, ids=lambda a: a.name)
    @settings(max_examples=50, deadline=None)
    @given(
        steps=st.lists(
            st.tuples(st.floats(min_value=0, max_value=20), st.integers(1, 3)), max_size=30
        )
    )
    async def test_peek_predicts_hit(
        self, algorithm: Algorithm, steps: list[tuple[float, int]]
    ) -> None:
        clock = ManualClock(start=1_000)
        limiter = Limiter(MemoryBackend(clock=clock), algorithm)
        rates = "3/10s; 5/30s"
        for gap, cost in steps:
            clock.advance(gap)
            seen = await limiter.peek("k", rates, cost=cost)
            done = await limiter.hit("k", rates, cost=cost)
            assert seen.allowed == done.allowed
            assert seen.retry_after == pytest.approx(done.retry_after)
            if done.allowed:
                # The hit reports what is left after its own charge, on the
                # rate that will run out first; peek, what was there before.
                after = await limiter.peek("k", rates)
                assert after.remaining == done.remaining
            else:
                assert seen.remaining == done.remaining


class TestPeekFailures:
    @pytest.mark.parametrize(("policy", "allowed"), [("allow", True), ("deny", False)])
    async def test_policy_applies(self, clock: ManualClock, policy: str, allowed: bool) -> None:
        backend = Switchable(clock)
        limiter = Limiter(backend, on_backend_error=policy)  # type: ignore[arg-type]
        backend.down = True
        result = await limiter.peek("user:1", "5/minute")
        assert result.degraded
        assert result.allowed is allowed

    async def test_raise_policy(self, clock: ManualClock) -> None:
        backend = Switchable(clock)
        backend.down = True
        with pytest.raises(BackendError):
            await Limiter(backend).peek("user:1", "5/minute")


class TestReset:
    async def test_an_exhausted_key_starts_over(self, limiter: Limiter) -> None:
        await limiter.hit("user:1", "1/minute")
        assert not (await limiter.hit("user:1", "1/minute")).allowed
        await limiter.reset("user:1", "1/minute")
        assert (await limiter.hit("user:1", "1/minute")).allowed

    async def test_only_the_given_rates_and_key(self, limiter: Limiter) -> None:
        await limiter.hit("user:1", "1/minute; 5/hour")
        await limiter.hit("user:2", "1/minute")
        await limiter.reset("user:1", "1/minute")
        assert (await limiter.peek("user:1", "1/minute")).remaining == 1
        assert (await limiter.peek("user:1", "5/hour")).remaining == 4
        assert (await limiter.peek("user:2", "1/minute")).remaining == 0

    async def test_other_prefixes_are_untouched(self, clock: ManualClock) -> None:
        backend = MemoryBackend(clock=clock)
        mine, theirs = Limiter(backend, prefix="a"), Limiter(backend, prefix="b")
        await mine.hit("user:1", "1/minute")
        await theirs.hit("user:1", "1/minute")
        await mine.reset("user:1", "1/minute")
        assert (await mine.peek("user:1", "1/minute")).remaining == 1
        assert (await theirs.peek("user:1", "1/minute")).remaining == 0

    async def test_resetting_a_missing_key_is_fine(self, limiter: Limiter) -> None:
        await limiter.reset("nobody", "1/minute")

    async def test_the_deny_cache_forgets(self, clock: ManualClock) -> None:
        limiter = Limiter(MemoryBackend(clock=clock), deny_cache=DenyCache(clock=clock))
        await limiter.hit("user:1", "1/minute")
        assert not (await limiter.hit("user:1", "1/minute")).allowed
        assert limiter.deny_cache is not None
        assert len(limiter.deny_cache) == 1
        await limiter.reset("user:1", "1/minute")
        assert len(limiter.deny_cache) == 0
        assert (await limiter.hit("user:1", "1/minute")).allowed

    async def test_failures_raise_whatever_the_policy(self, clock: ManualClock) -> None:
        backend = Switchable(clock)
        breaker = CircuitBreaker(failure_threshold=1, recovery_timeout=10, clock=clock)
        limiter = Limiter(backend, on_backend_error="allow", breaker=breaker)
        backend.down = True
        with pytest.raises(BackendError):
            await limiter.reset("user:1", "1/minute")
        with pytest.raises(CircuitOpenError):
            await limiter.reset("user:1", "1/minute")
