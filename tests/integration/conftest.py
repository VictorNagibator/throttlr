"""Fixtures for tests against a real Redis server.

Where Redis comes from, in order of preference:

1. ``THROTTLR_REDIS_URL``: an already running server (fast local iteration);
2. otherwise a disposable container started with testcontainers
   (image from ``THROTTLR_REDIS_IMAGE``, default ``redis:7-alpine``).

If neither works the tests are skipped, unless ``THROTTLR_REQUIRE_REDIS`` is
set, which CI does, so integration tests can never be skipped silently there.
"""

import os
from collections.abc import AsyncIterator, Iterator

import pytest
from redis.asyncio import BlockingConnectionPool, Redis


@pytest.fixture(scope="session")
def redis_url() -> Iterator[str]:
    if url := os.environ.get("THROTTLR_REDIS_URL"):
        yield url
        return

    try:
        from testcontainers.community.redis import RedisContainer

        container = RedisContainer(os.environ.get("THROTTLR_REDIS_IMAGE", "redis:7-alpine"))
        container.start()
    except Exception as exc:  # Docker missing, daemon down, image pull failed...
        if os.environ.get("THROTTLR_REQUIRE_REDIS"):
            raise
        pytest.skip(f"Redis is not available: {exc}")

    try:
        host = container.get_container_host_ip()
        port = container.get_exposed_port(6379)
        yield f"redis://{host}:{port}/0"
    finally:
        container.stop()


@pytest.fixture
async def redis_client(redis_url: str) -> AsyncIterator[Redis]:
    """A client bound to the current test's event loop, on an empty database.

    Uses a BlockingConnectionPool, the recommended setup for rate limiting
    under load: when all connections are busy, callers wait for a free one
    instead of failing with "Too many connections".
    """
    client = Redis(connection_pool=BlockingConnectionPool.from_url(redis_url, max_connections=20))
    await client.flushdb()
    try:
        yield client
    finally:
        await client.aclose(close_connection_pool=True)
