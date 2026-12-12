"""Parity: the Lua scripts must decide exactly like the Python reference.

Hypothesis generates random traffic against compound limits; the same
requests go through MemoryBackend (pure Python algorithms) and RedisBackend
(Lua), both driven by one ManualClock. Any divergence, such as a rounding
difference, an off-by-one at a window edge or a missed commit, shows up as a
shrunk, minimal counterexample.
"""

import asyncio

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from redis.asyncio import Redis

from throttlr import Limiter, ManualClock, Rate
from throttlr.algorithms import GCRA, Algorithm, FixedWindow, SlidingLog, SlidingWindow, TokenBucket
from throttlr.backends import MemoryBackend, RedisBackend

pytestmark = pytest.mark.integration

RATES = (Rate(5, 10), Rate(2, 3))

traffic = st.lists(
    st.tuples(
        st.floats(min_value=0, max_value=8, allow_nan=False),  # gap before the request
        st.integers(min_value=1, max_value=2),  # cost
        st.sampled_from(["a", "b"]),  # two clients, to catch key mix-ups
    ),
    min_size=1,
    max_size=40,
)


@pytest.mark.parametrize(
    "algorithm",
    [
        FixedWindow(),
        SlidingWindow(),
        SlidingLog(),
        TokenBucket(),
        GCRA(),
    ],
    ids=lambda a: a.name,
)
@settings(
    max_examples=75,
    deadline=None,  # network round-trips make timing irrelevant here
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(steps=traffic)
def test_redis_matches_reference(
    redis_url: str, algorithm: Algorithm, steps: list[tuple[float, int, str]]
) -> None:
    async def scenario() -> None:
        clock = ManualClock(start=1_000_000)
        client = Redis.from_url(redis_url)
        try:
            await client.flushdb()
            reference = Limiter(MemoryBackend(clock=clock), algorithm)
            redis = Limiter(RedisBackend(client, clock=clock), algorithm)
            for gap, cost, key in steps:
                clock.advance(gap)
                expected = await reference.hit(key, *RATES, cost=cost)
                actual = await redis.hit(key, *RATES, cost=cost)
                assert (actual.allowed, actual.remaining, actual.limit) == (
                    expected.allowed,
                    expected.remaining,
                    expected.limit,
                )
                assert actual.retry_after == pytest.approx(expected.retry_after, abs=1e-6)
                assert actual.reset_after == pytest.approx(expected.reset_after, abs=1e-6)
        finally:
            await client.aclose()

    asyncio.run(scenario())
