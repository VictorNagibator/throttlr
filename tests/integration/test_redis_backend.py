import asyncio

import pytest
from redis.asyncio import Redis

from throttlr import Limiter, ManualClock, Rate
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
    before = await redis_client.hgetall(fast.key)

    results = (await backend.apply(algorithm, [fast, slow], 1)).results

    assert [r.allowed for r in results] == [True, False]
    assert await redis_client.hgetall(fast.key) == before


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
