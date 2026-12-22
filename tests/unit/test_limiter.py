from collections.abc import Callable

import pytest

from throttlr import (
    FixedWindow,
    Limiter,
    ManualClock,
    MemoryBackend,
    Rate,
    RateLimitExceeded,
    RateParseError,
    SyncLimiter,
    TokenBucket,
)


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def make_limiter(clock: ManualClock) -> Callable[..., Limiter]:
    def factory(**kwargs: object) -> Limiter:
        return Limiter(MemoryBackend(clock=clock), **kwargs)  # type: ignore[arg-type]

    return factory


@pytest.fixture
def limiter(make_limiter: Callable[..., Limiter]) -> Limiter:
    return make_limiter()


class TestConstruction:
    def test_defaults(self) -> None:
        limiter = Limiter()
        assert isinstance(limiter.backend, MemoryBackend)
        assert isinstance(limiter.algorithm, TokenBucket)
        assert limiter.prefix == "throttlr"
        assert "Limiter(" in repr(limiter)

    def test_prefix(self) -> None:
        assert Limiter(prefix="billing").prefix == "billing"

    @pytest.mark.parametrize("prefix", ["", "a{b", "a}b"])
    def test_rejects_bad_prefix(self, prefix: str) -> None:
        with pytest.raises(ValueError, match="prefix"):
            Limiter(prefix=prefix)


class TestHit:
    async def test_single_rate(self, limiter: Limiter) -> None:
        results = [await limiter.hit("u", "2/minute") for _ in range(3)]
        assert [r.allowed for r in results] == [True, True, False]
        assert results[0].limit == 2

    @pytest.mark.parametrize(
        "spec",
        [
            Rate(2, 60),
            "2/minute",
            (Rate(2, 60),),
            [Rate(2, 60), Rate(2, 60)],  # duplicates collapse into one rate
        ],
    )
    async def test_accepts_all_rate_spec_forms(self, limiter: Limiter, spec: object) -> None:
        await limiter.hit("u", spec)  # type: ignore[arg-type]
        result = await limiter.hit("u", spec)  # type: ignore[arg-type]
        assert result.remaining == 0

    async def test_keys_are_independent(self, limiter: Limiter) -> None:
        await limiter.hit("alice", "1/minute")
        assert (await limiter.hit("bob", "1/minute")).allowed
        assert not (await limiter.hit("alice", "1/minute")).allowed

    async def test_recovers_over_time(self, limiter: Limiter, clock: ManualClock) -> None:
        await limiter.hit("u", "1/second")
        denied = await limiter.hit("u", "1/second")
        clock.advance(denied.retry_after)
        assert (await limiter.hit("u", "1/second")).allowed

    async def test_weighted_cost(self, limiter: Limiter) -> None:
        assert (await limiter.hit("team", "1000/minute", cost=600)).allowed
        result = await limiter.hit("team", "1000/minute", cost=600)
        assert not result.allowed
        assert result.remaining == 400

    async def test_algorithm_is_pluggable(self, make_limiter: Callable[..., Limiter]) -> None:
        limiter = make_limiter(algorithm=FixedWindow())
        assert limiter.algorithm.name == "fixed_window"
        assert (await limiter.hit("u", "1/s")).allowed


class TestCompound:
    async def test_denied_request_consumes_nothing(self, limiter: Limiter) -> None:
        # The headline guarantee: hitting the daily cap must not burn
        # per-second capacity.
        rates = "5/second; 1/day"
        assert (await limiter.hit("u", rates)).allowed
        for _ in range(10):
            assert not (await limiter.hit("u", rates)).allowed
        per_second_only = await limiter.hit("u", "5/second")
        assert per_second_only.remaining == 3  # only the one admitted request counted

    async def test_reports_binding_rate_when_denied(self, limiter: Limiter) -> None:
        await limiter.hit("u", "1/second; 1/hour")
        result = await limiter.hit("u", "1/second; 1/hour")
        assert not result.allowed
        assert result.retry_after == pytest.approx(3600)  # waiting 1s would not help

    async def test_reports_tightest_rate_when_allowed(self, limiter: Limiter) -> None:
        result = await limiter.hit("u", "100/second; 3/minute")
        assert result.limit == 3
        assert result.remaining == 2

    async def test_varargs_and_strings_mix(self, limiter: Limiter) -> None:
        result = await limiter.hit("u", Rate(100, 1), "3/minute")
        assert result.limit == 3


class TestValidation:
    async def test_empty_key(self, limiter: Limiter) -> None:
        with pytest.raises(ValueError, match="key"):
            await limiter.hit("", "1/s")

    async def test_no_rates(self, limiter: Limiter) -> None:
        with pytest.raises(ValueError, match="at least one rate"):
            await limiter.hit("u")

    async def test_bad_rate_string(self, limiter: Limiter) -> None:
        with pytest.raises(RateParseError):
            await limiter.hit("u", "lots/s")

    @pytest.mark.parametrize("key", [42, None, b"user"])
    async def test_non_str_key(self, limiter: Limiter, key: object) -> None:
        with pytest.raises(TypeError, match="key must be a str"):
            await limiter.hit(key, "1/s")  # type: ignore[arg-type]

    @pytest.mark.parametrize("spec", [10, 1.5, None])
    async def test_non_rate_spec(self, limiter: Limiter, spec: object) -> None:
        with pytest.raises(TypeError, match="expected a Rate, a rate string"):
            await limiter.hit("u", spec)  # type: ignore[arg-type]

    async def test_bad_iterable_item(self, limiter: Limiter) -> None:
        with pytest.raises(TypeError, match="expected Rate"):
            await limiter.hit("u", ["1/s"])  # type: ignore[list-item]

    @pytest.mark.parametrize("cost", [0, -1])
    async def test_non_positive_cost(self, limiter: Limiter, cost: int) -> None:
        with pytest.raises(ValueError, match="cost must be >= 1"):
            await limiter.hit("u", "1/s", cost=cost)

    @pytest.mark.parametrize("cost", [1.5, True])
    async def test_non_int_cost(self, limiter: Limiter, cost: object) -> None:
        with pytest.raises(TypeError, match="cost must be an int"):
            await limiter.hit("u", "1/s", cost=cost)  # type: ignore[arg-type]

    async def test_cost_above_smallest_limit(self, limiter: Limiter) -> None:
        with pytest.raises(ValueError, match="could never pass"):
            await limiter.hit("u", "100/s; 5/minute", cost=6)


class TestEnforce:
    async def test_returns_result_when_allowed(self, limiter: Limiter) -> None:
        result = await limiter.enforce("u", "1/s")
        assert result.allowed

    async def test_raises_when_denied(self, limiter: Limiter) -> None:
        await limiter.enforce("u", "1/s")
        with pytest.raises(RateLimitExceeded) as exc_info:
            await limiter.enforce("u", "1/s")
        assert exc_info.value.result.retry_after > 0


class TestDecorator:
    async def test_shared_limit_by_default(self, limiter: Limiter) -> None:
        @limiter.limit("2/minute")
        async def ping() -> str:
            return "pong"

        assert await ping() == "pong"
        assert await ping() == "pong"
        with pytest.raises(RateLimitExceeded):
            await ping()

    async def test_key_from_arguments(self, limiter: Limiter) -> None:
        @limiter.limit("1/minute", key=lambda user, **_: f"user:{user}")
        async def action(user: str, *, verbose: bool = False) -> str:
            return user

        assert await action("alice") == "alice"
        assert await action("bob", verbose=True) == "bob"
        with pytest.raises(RateLimitExceeded):
            await action("alice")

    async def test_static_key_is_shared_across_functions(self, limiter: Limiter) -> None:
        @limiter.limit("1/minute", key="shared")
        async def first() -> None: ...

        @limiter.limit("1/minute", key="shared")
        async def second() -> None: ...

        await first()
        with pytest.raises(RateLimitExceeded):
            await second()

    async def test_function_not_called_when_denied(self, limiter: Limiter) -> None:
        calls = 0

        @limiter.limit("1/minute")
        async def side_effect() -> None:
            nonlocal calls
            calls += 1

        await side_effect()
        with pytest.raises(RateLimitExceeded):
            await side_effect()
        assert calls == 1

    def test_preserves_metadata(self, limiter: Limiter) -> None:
        @limiter.limit("1/s")
        async def documented() -> None:
            """Docs."""

        assert documented.__name__ == "documented"
        assert documented.__doc__ == "Docs."

    def test_rejects_sync_functions(self, limiter: Limiter) -> None:
        with pytest.raises(TypeError, match="async functions only"):

            @limiter.limit("1/s")  # type: ignore[arg-type]
            def blocking() -> None: ...

    def test_validates_rates_at_decoration_time(self, limiter: Limiter) -> None:
        with pytest.raises(RateParseError):
            limiter.limit("oops")


class TestBindingRate:
    async def test_single_rate_is_reported(self, limiter: Limiter) -> None:
        result = await limiter.hit("u", "5/minute")
        assert result.rate == Rate(5, 60)

    async def test_compound_reports_the_binding_rate(self, limiter: Limiter) -> None:
        allowed = await limiter.hit("u", "100/second; 3/minute")
        assert allowed.rate == Rate(3, 60)
        await limiter.hit("u", "1/second; 100/minute")
        denied = await limiter.hit("u", "1/second; 100/minute")
        assert denied.rate == Rate(1, 1)


@pytest.mark.parametrize(("key", "error"), [(42, TypeError), ("", ValueError), ("}x", ValueError)])
def test_decorators_reject_an_invalid_key_at_decoration_time(
    key: object, error: type[Exception]
) -> None:
    # An int used to be ignored: all callers shared one limit per function.
    with pytest.raises(error, match="key must"):
        Limiter().limit("1/s", key=key)  # type: ignore[arg-type]
    with pytest.raises(error, match="key must"):
        SyncLimiter().limit("1/s", key=key)  # type: ignore[arg-type]
