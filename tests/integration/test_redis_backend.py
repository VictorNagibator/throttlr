import asyncio
import struct

import pytest
from redis.asyncio import Redis

from throttlr import DenyCache, Limiter, ManualClock, MemoryBackend, Rate
from throttlr.algorithms import GCRA, Algorithm, FixedWindow, SlidingLog, SlidingWindow, TokenBucket
from throttlr.backends import Backend, Check, RedisBackend

pytestmark = pytest.mark.integration

ALGORITHMS = [FixedWindow(), SlidingWindow(), SlidingLog(), TokenBucket(), GCRA()]


@pytest.fixture
def backend(redis_client: Redis) -> RedisBackend:
    """Backend on server time, as in production."""
    return RedisBackend(redis_client)


def test_satisfies_protocol(backend: RedisBackend) -> None:
    assert isinstance(backend, Backend)


@pytest.mark.parametrize("algorithm", ALGORITHMS)
async def test_admits_up_to_limit(backend: RedisBackend, algorithm: Algorithm) -> None:
    limiter = Limiter(backend, algorithm)
    results = [await limiter.hit("u", "3/hour") for _ in range(4)]
    assert [r.allowed for r in results] == [True, True, True, False]
    assert [r.remaining for r in results] == [2, 1, 0, 0]
    assert results[-1].retry_after > 0


@pytest.mark.parametrize("algorithm", ALGORITHMS)
async def test_compound_denial_writes_nothing(
    backend: RedisBackend, redis_client: Redis, algorithm: Algorithm
) -> None:
    fast, slow = Check("t:{u}:fast", Rate(10, 1)), Check("t:{u}:slow", Rate(1, 3600))
    await backend.apply(algorithm, [fast, slow], 1)
    before = await redis_client.get(fast.key)

    results = (await backend.apply(algorithm, [fast, slow], 1)).results

    assert [r.allowed for r in results] == [True, False]
    assert await redis_client.get(fast.key) == before


@pytest.mark.parametrize("algorithm", ALGORITHMS)
async def test_no_overshoot_under_concurrency(backend: RedisBackend, algorithm: Algorithm) -> None:
    limiter = Limiter(backend, algorithm)
    results = await asyncio.gather(*(limiter.hit("hot", "100/hour") for _ in range(500)))
    assert sum(r.allowed for r in results) == 100


@pytest.mark.parametrize("algorithm", ALGORITHMS)
async def test_keys_get_an_expiry(
    backend: RedisBackend, redis_client: Redis, algorithm: Algorithm
) -> None:
    await backend.apply(algorithm, [Check("k", Rate(5, 60))], 1)
    ttl_ms = await redis_client.pttl("k")
    # A sliding window keeps the counter for one extra window, until it has
    # slid out completely; every other algorithm is done within one period.
    periods = 2 if isinstance(algorithm, SlidingWindow) else 1
    assert 0 < ttl_ms <= periods * 60_000


async def test_denied_first_request_creates_no_key(
    backend: RedisBackend, redis_client: Redis
) -> None:
    a, b = Check("t:{u}:a", Rate(1, 60)), Check("t:{u}:b", Rate(1, 60))
    await backend.apply(TokenBucket(), [b], 1)  # exhaust b only
    await backend.apply(TokenBucket(), [a, b], 1)  # denied by b
    assert await redis_client.exists(a.key) == 0


async def test_manual_clock_controls_time(redis_client: Redis) -> None:
    clock = ManualClock(start=1_000)
    limiter = Limiter(RedisBackend(redis_client, clock=clock))
    await limiter.hit("u", "1/minute")
    denied = await limiter.hit("u", "1/minute")
    assert denied.retry_after == pytest.approx(60)
    clock.advance(denied.retry_after)
    assert (await limiter.hit("u", "1/minute")).allowed


async def test_survives_script_cache_flush(backend: RedisBackend, redis_client: Redis) -> None:
    # After a Redis restart or failover the script cache is empty: EVALSHA
    # gets NOSCRIPT and the client must transparently reload the script.
    limiter = Limiter(backend)
    await limiter.hit("u", "5/minute")
    await redis_client.script_flush()
    result = await limiter.hit("u", "5/minute")
    assert result.remaining == 3


async def test_works_with_decoded_responses(redis_url: str) -> None:
    client = Redis.from_url(redis_url, decode_responses=True)
    try:
        await client.flushdb()
        result = await Limiter(RedisBackend(client)).hit("u", "2/minute")
        assert (result.allowed, result.remaining) == (True, 1)
    finally:
        await client.aclose()


async def test_clear_only_touches_matching_keys(backend: RedisBackend, redis_client: Redis) -> None:
    limiter = Limiter(backend)
    for i in range(1200):  # more than one SCAN/UNLINK batch
        await redis_client.set(f"throttlr:filler:{i}", 1)
    await limiter.hit("u", "1/minute")
    await redis_client.set("unrelated", 1)

    await backend.clear()

    assert await redis_client.keys("throttlr:*") == []
    assert await redis_client.get("unrelated") == b"1"
    assert (await limiter.hit("u", "1/minute")).allowed


async def test_from_url_owns_and_closes_client(redis_url: str) -> None:
    async with RedisBackend.from_url(redis_url) as backend:
        assert (await Limiter(backend).hit("owned", "1/minute")).allowed


async def test_clear_on_empty_database(backend: RedisBackend, redis_client: Redis) -> None:
    await backend.clear()
    assert await redis_client.dbsize() == 0


async def test_results_carry_their_rate(backend: RedisBackend) -> None:
    result = await Limiter(backend).hit("u", "100/second; 3/minute")
    assert result.rate == Rate(3, 60)


async def test_reports_server_time_from_its_epoch(
    backend: RedisBackend, redis_client: Redis
) -> None:
    outcome = await backend.apply(FixedWindow(), [Check("k", Rate(5, 60))], 1)
    seconds, micros = await redis_client.time()
    # Same instant, counted from 2025-01-01T00:00:00Z instead of 1970.
    assert outcome.now == pytest.approx(seconds + micros / 1e6 - 1_735_689_600, abs=1)


async def test_reports_test_clock_time(redis_client: Redis) -> None:
    backend = RedisBackend(redis_client, clock=ManualClock(start=123.5))
    outcome = await backend.apply(FixedWindow(), [Check("k", Rate(5, 60))], 1)
    assert outcome.now == 123.5


@pytest.mark.parametrize("algorithm", ALGORITHMS)
async def test_adjust_writes_state_with_an_expiry(
    backend: RedisBackend, redis_client: Redis, algorithm: Algorithm
) -> None:
    # A day-long window: on server time, a shorter one could roll over
    # between the two calls and (correctly) drop the fixed window refund.
    check = Check("k", Rate(5, 86_400))
    charged = await backend.apply(algorithm, [check], 3)
    refunded = await backend.adjust(algorithm, [check], -2, charged.now)
    assert refunded.results[0].remaining == 4
    assert (await backend.apply(algorithm, [check], 4)).results[0].allowed
    assert await redis_client.pttl("k") > 0


@pytest.mark.parametrize("algorithm", ALGORITHMS)
async def test_reservation_round_trip(backend: RedisBackend, algorithm: Algorithm) -> None:
    limiter = Limiter(backend, algorithm)
    async with limiter.reserve("team", "100/day", cost=40) as reservation:
        assert reservation.result.remaining == 60
        result = await reservation.commit(10)
    assert result.remaining == 90
    assert (await limiter.hit("team", "100/day", cost=90)).allowed


@pytest.mark.parametrize("algorithm", ALGORITHMS)
async def test_state_is_stored_as_packed_doubles(redis_client: Redis, algorithm: Algorithm) -> None:
    # The stored bytes are exactly the Python State tuple, value for value.
    rate = Rate(5, 60)
    backend = RedisBackend(redis_client, clock=ManualClock(start=1234.5678))
    await backend.apply(algorithm, [Check("k", rate)], 2)
    raw = await redis_client.get("k")
    assert isinstance(raw, bytes)
    stored = struct.unpack(f"<{len(raw) // 8}d", raw)
    assert stored == algorithm.evaluate(None, rate, 2, 1234.5678).state


async def test_long_sliding_log_matches_memory(redis_client: Redis) -> None:
    # More entries than one struct call packs (64 entries = 128 doubles), so
    # the chunked encoding and decoding are exercised.
    rate = Rate(300, 3600)
    redis_clock, memory_clock = ManualClock(start=10.0), ManualClock(start=10.0)
    redis_backend = RedisBackend(redis_client, clock=redis_clock)
    memory_backend = MemoryBackend(clock=memory_clock)
    check = [Check("log", rate)]
    first = 0.0
    for step in range(320):
        cost = 1 + step % 2
        actual = await redis_backend.apply(SlidingLog(), check, cost)
        expected = await memory_backend.apply(SlidingLog(), check, cost)
        assert actual.results == expected.results
        if step == 0:
            first = actual.now
        redis_clock.advance(0.37)
        memory_clock.advance(0.37)
    # A refund of the very first entry must find it among all the others.
    actual = await redis_backend.adjust(SlidingLog(), check, -1, first)
    expected = await memory_backend.adjust(SlidingLog(), check, -1, first)
    assert actual.results == expected.results
    raw = await redis_client.get("log")
    assert raw is not None
    assert len(raw) // 16 > 64


@pytest.mark.parametrize("algorithm", ALGORITHMS)
async def test_deny_cache_answers_without_redis(
    backend: RedisBackend, redis_client: Redis, algorithm: Algorithm
) -> None:
    limiter = Limiter(backend, algorithm, deny_cache=DenyCache())
    results = [await limiter.hit("u", "2/hour") for _ in range(3)]
    assert not results[-1].allowed
    await redis_client.flushdb()  # Redis forgets; the cache still knows
    cached = await limiter.hit("u", "2/hour")
    assert not cached.allowed
    assert cached.retry_after == pytest.approx(results[-1].retry_after, abs=1.0)
    assert (await limiter.hit("other", "2/hour")).allowed


@pytest.mark.parametrize("algorithm", ALGORITHMS)
async def test_peek_writes_nothing(
    backend: RedisBackend, redis_client: Redis, algorithm: Algorithm
) -> None:
    check = Check("t:{u}:k", Rate(3, 60))
    result = (await backend.peek(algorithm, [check], 1)).results[0]
    assert (result.allowed, result.remaining) == (True, 3)
    assert await redis_client.exists(check.key) == 0

    await backend.apply(algorithm, [check], 2)
    before = await redis_client.get(check.key)
    result = (await backend.peek(algorithm, [check], 2)).results[0]
    assert (result.allowed, result.remaining) == (False, 1)
    assert result.retry_after > 0
    assert await redis_client.get(check.key) == before


async def test_reset_deletes_only_its_keys(backend: RedisBackend, redis_client: Redis) -> None:
    limiter = Limiter(backend)
    await limiter.hit("u", "1/minute; 5/hour")
    await limiter.hit("v", "1/minute")
    await limiter.reset("u", "1/minute")
    assert (await limiter.hit("u", "1/minute")).allowed
    assert (await limiter.peek("u", "5/hour")).remaining == 4
    assert not (await limiter.hit("v", "1/minute")).allowed
    await backend.reset([])  # nothing to do, no round trip
