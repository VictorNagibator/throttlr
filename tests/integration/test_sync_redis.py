"""SyncLimiter over a real Redis: an asyncio client on the limiter's loop thread."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from redis import Redis as SyncRedis

from throttlr import Limiter, RateLimitExceeded, SyncLimiter
from throttlr.backends import RedisBackend

pytestmark = pytest.mark.integration


@pytest.fixture
def flushed(redis_url: str) -> str:
    with SyncRedis.from_url(redis_url) as client:
        client.flushdb()
    return redis_url


def test_threads_share_one_limit(flushed: str) -> None:
    with SyncLimiter(Limiter(RedisBackend.from_url(flushed))) as limiter:
        with ThreadPoolExecutor(16) as pool:
            results = list(pool.map(lambda _: limiter.hit("hot", "40/hour"), range(200)))
        assert sum(r.allowed for r in results) == 40
        assert limiter.peek("hot", "40/hour").remaining == 0
        limiter.reset("hot", "40/hour")
        assert limiter.peek("hot", "40/hour").remaining == 40


def test_reservations_and_the_decorator(flushed: str) -> None:
    with SyncLimiter(Limiter(RedisBackend.from_url(flushed))) as limiter:
        with limiter.reserve("team", "1000/minute", cost=400) as reservation:
            assert reservation.commit(100).remaining == 900

        @limiter.limit("1/minute")
        def job() -> int:
            return 1

        assert job() == 1
        with pytest.raises(RateLimitExceeded):
            job()
