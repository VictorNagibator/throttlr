"""RedisBackend against a real Redis Cluster (three primaries in CI)."""

import asyncio
import random

import pytest
from redis.asyncio import RedisCluster

from throttlr import Limiter, ManualClock, MemoryBackend, Rate
from throttlr.algorithms import GCRA, Algorithm, FixedWindow, SlidingLog, SlidingWindow, TokenBucket
from throttlr.backends import RedisBackend

pytestmark = pytest.mark.integration

ALGORITHMS: list[Algorithm] = [FixedWindow(), SlidingWindow(), SlidingLog(), TokenBucket(), GCRA()]
COMPOUND = "3/minute; 5/hour"
# Enough keys to land on every primary of a small cluster.
KEYS = [f"user:{i}" for i in range(30)]


@pytest.fixture
def backend(cluster_client: RedisCluster) -> RedisBackend:
    return RedisBackend(cluster_client)


async def test_keys_are_spread_over_every_primary(cluster_client: RedisCluster) -> None:
    primaries = {node.name for node in cluster_client.get_primaries()}
    nodes = [cluster_client.get_node_from_key(f"throttlr:{{{key}}}:x") for key in KEYS]
    used = {node.name for node in nodes if node is not None}
    assert used == primaries
    assert len(primaries) > 1


@pytest.mark.parametrize("algorithm", ALGORITHMS, ids=lambda a: a.name)
async def test_compound_limits_on_every_node(backend: RedisBackend, algorithm: Algorithm) -> None:
    limiter = Limiter(backend, algorithm)
    for key in KEYS:
        results = [await limiter.hit(key, COMPOUND) for _ in range(4)]
        assert [r.allowed for r in results] == [True, True, True, False]
        assert results[-1].retry_after > 0


@pytest.mark.parametrize("algorithm", ALGORITHMS, ids=lambda a: a.name)
async def test_concurrent_requests_never_exceed_the_limit(
    backend: RedisBackend, algorithm: Algorithm
) -> None:
    limiter = Limiter(backend, algorithm)
    results = await asyncio.gather(*(limiter.hit("hot", COMPOUND) for _ in range(50)))
    assert sum(r.allowed for r in results) == 3


async def test_reservations(backend: RedisBackend) -> None:
    limiter = Limiter(backend)
    async with limiter.reserve("team:7", "1000/minute", cost=400) as reservation:
        quota = await reservation.commit(100)
    assert quota.remaining == 900


async def test_peek_and_reset_on_every_node(backend: RedisBackend) -> None:
    limiter = Limiter(backend)
    for key in KEYS:
        await limiter.hit(key, COMPOUND, cost=3)
        assert not (await limiter.peek(key, COMPOUND)).allowed
        await limiter.reset(key, COMPOUND)
        assert (await limiter.peek(key, COMPOUND)).remaining == 3


async def test_matches_the_memory_backend(cluster_client: RedisCluster) -> None:
    # A short parity run through the cluster client, on one clock.
    clock = ManualClock(start=1_000_000)
    rng = random.Random(7)
    for algorithm in ALGORITHMS:
        reference = Limiter(MemoryBackend(clock=clock), algorithm)
        cluster = Limiter(RedisBackend(cluster_client, clock=clock), algorithm)
        for _ in range(200):
            clock.advance(rng.choice([0.0, 0.1, 1.0, 7.5]))
            key = rng.choice(KEYS[:6])
            cost = rng.randint(1, 3)
            expected = await reference.hit(key, Rate(5, 10), Rate(20, 60), cost=cost)
            actual = await cluster.hit(key, Rate(5, 10), Rate(20, 60), cost=cost)
            assert actual.allowed == expected.allowed
            assert actual.remaining == expected.remaining
            assert actual.retry_after == pytest.approx(expected.retry_after, abs=1e-6)


async def test_scripts_are_reloaded_after_a_flush(
    backend: RedisBackend, cluster_client: RedisCluster
) -> None:
    limiter = Limiter(backend)
    await limiter.hit("a", "5/minute")
    await cluster_client.execute_command("SCRIPT FLUSH", target_nodes=RedisCluster.PRIMARIES)
    for key in KEYS:
        assert (await limiter.hit(key, "5/minute")).allowed


async def test_clear_reaches_every_primary(
    backend: RedisBackend, cluster_client: RedisCluster
) -> None:
    limiter = Limiter(backend)
    for key in KEYS:
        await limiter.hit(key, COMPOUND)
    await cluster_client.set("unrelated", "kept")
    await backend.clear()
    remaining = [key async for key in cluster_client.scan_iter(match="throttlr:*")]
    assert remaining == []
    assert await cluster_client.get("unrelated") == b"kept"


async def test_from_url_with_decoded_responses(
    cluster_url: str, cluster_client: RedisCluster
) -> None:
    async with RedisBackend.from_url(cluster_url, cluster=True, decode_responses=True) as backend:
        limiter = Limiter(backend)
        assert (await limiter.hit("decoded", "1/minute")).allowed
        assert not (await limiter.hit("decoded", "1/minute")).allowed
