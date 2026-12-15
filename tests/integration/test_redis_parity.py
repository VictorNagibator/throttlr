"""Parity: the Lua scripts must decide exactly like the Python reference.

Hypothesis generates random traffic against compound limits, mixing hits
with reservation adjustments (refunds and extra charges) and peeks; the same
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

from throttlr import ManualClock, Rate
from throttlr.algorithms import GCRA, Algorithm, FixedWindow, SlidingLog, SlidingWindow, TokenBucket
from throttlr.backends import Check, MemoryBackend, Outcome, RedisBackend

pytestmark = pytest.mark.integration

RATES = (Rate(5, 10), Rate(2, 3))

# Each step: gap before it, then either a hit (cost 1..2) or an adjustment of
# the client's last admitted hit (signed delta), for one of two clients.
step = st.tuples(
    st.floats(min_value=0, max_value=8, allow_nan=False),
    st.sampled_from(["hit", "adjust", "peek"]),
    st.integers(min_value=-2, max_value=3),
    st.sampled_from(["a", "b"]),  # two clients, to catch key mix-ups
)
traffic = st.lists(step, min_size=1, max_size=40)

ALGORITHMS = [FixedWindow(), SlidingWindow(), SlidingLog(), TokenBucket(), GCRA()]


def checks_for(client: str) -> list[Check]:
    # Same hash tag for both rates, as the Limiter would build them.
    return [Check(f"throttlr:{{{client}}}:{rate}", rate) for rate in RATES]


def assert_same(actual: Outcome, expected: Outcome) -> None:
    assert actual.now == expected.now
    for a, e in zip(actual.results, expected.results, strict=True):
        assert (a.allowed, a.remaining, a.limit) == (e.allowed, e.remaining, e.limit)
        assert a.retry_after == pytest.approx(e.retry_after, abs=1e-6)
        assert a.reset_after == pytest.approx(e.reset_after, abs=1e-6)


@pytest.mark.parametrize("algorithm", ALGORITHMS, ids=lambda a: a.name)
@settings(
    max_examples=75,
    deadline=None,  # network round-trips make timing irrelevant here
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(steps=traffic)
def test_redis_matches_reference(
    redis_url: str, algorithm: Algorithm, steps: list[tuple[float, str, int, str]]
) -> None:
    async def scenario() -> None:
        clock = ManualClock(start=1_000_000)
        client = Redis.from_url(redis_url)
        try:
            await client.flushdb()
            reference = MemoryBackend(clock=clock)
            redis = RedisBackend(client, clock=clock)
            charged_at: dict[str, float] = {}  # client -> time of its last admitted hit
            for gap, kind, amount, key in steps:
                clock.advance(gap)
                checks = checks_for(key)
                if kind == "adjust" and key in charged_at:
                    when = charged_at[key]
                    expected = await reference.adjust(algorithm, checks, amount, when)
                    actual = await redis.adjust(algorithm, checks, amount, when)
                elif kind == "peek":
                    cost = 1 + abs(amount) % 2
                    expected = await reference.peek(algorithm, checks, cost)
                    actual = await redis.peek(algorithm, checks, cost)
                else:
                    cost = 1 + abs(amount) % 2
                    expected = await reference.apply(algorithm, checks, cost)
                    actual = await redis.apply(algorithm, checks, cost)
                    if expected.results[0].allowed and expected.results[1].allowed:
                        charged_at[key] = expected.now
                assert_same(actual, expected)
        finally:
            await client.aclose()

    asyncio.run(scenario())
