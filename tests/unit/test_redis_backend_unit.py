"""RedisBackend behaviour that needs no running Redis server."""

import asyncio
from typing import Any

import pytest
from redis.asyncio import Redis, RedisCluster
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

import throttlr.backends
from throttlr import BackendError, Limiter, ManualClock, Rate
from throttlr.algorithms import Decision, State
from throttlr.backends import RedisBackend
from throttlr.backends.redis import _load_script_source


class CustomAlgorithm:
    name = "custom"

    def evaluate(self, state: State | None, rate: Rate, cost: int, now: float) -> Decision:
        raise NotImplementedError

    def adjust(
        self, state: State | None, rate: Rate, delta: int, now: float, charged_at: float
    ) -> Decision:
        raise NotImplementedError


def unreachable_client() -> Redis:
    # Port 1 is reserved and closed: connecting fails immediately.
    # Without retries, which redis-py spreads over several seconds.
    return Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.5, retry=Retry(NoBackoff(), 0))


def test_lazy_export() -> None:
    assert throttlr.backends.RedisBackend is RedisBackend


def test_unknown_attribute() -> None:
    with pytest.raises(AttributeError, match="no attribute 'Nope'"):
        _ = throttlr.backends.Nope


@pytest.mark.parametrize(
    "name",
    [
        "fixed_window",
        "gcra",
        "sliding_log",
        "sliding_window",
        "token_bucket",
    ],
)
def test_script_is_algorithm_plus_driver(name: str) -> None:
    source = _load_script_source(name)
    assert source.index("local function evaluate") < source.index("redis.call('TIME')")


async def test_unsupported_algorithm() -> None:
    limiter = Limiter(RedisBackend(unreachable_client()), CustomAlgorithm())
    with pytest.raises(ValueError, match="not supported by RedisBackend"):
        await limiter.hit("u", "1/s")


async def test_connection_failure_becomes_backend_error() -> None:
    limiter = Limiter(RedisBackend(unreachable_client()))
    with pytest.raises(BackendError, match="token_bucket"):
        await limiter.hit("u", "1/s")


async def test_clear_failure_becomes_backend_error() -> None:
    with pytest.raises(BackendError, match="clear"):
        await RedisBackend(unreachable_client()).clear()


async def test_does_not_close_a_borrowed_client() -> None:
    client = unreachable_client()
    closed = False

    async def fake_aclose(close_connection_pool: bool | None = None) -> None:
        nonlocal closed
        closed = True

    client.aclose = fake_aclose  # type: ignore[method-assign]
    await RedisBackend(client).aclose()
    assert not closed


def test_repr() -> None:
    assert "time=server" in repr(RedisBackend(unreachable_client()))
    assert "ManualClock" in repr(RedisBackend(unreachable_client(), clock=ManualClock()))


class FakeReplyClient(Redis):
    """A client whose every command answers with a fixed reply."""

    def __init__(self, reply: object) -> None:
        super().__init__(host="127.0.0.1", port=1)
        self.reply = reply

    async def execute_command(self, *args: object, **options: object) -> object:
        return self.reply


@pytest.mark.parametrize("reply", [b"short", b"x" * 1000, "text", None, 42])
async def test_unexpected_reply_becomes_backend_error(reply: object) -> None:
    limiter = Limiter(RedisBackend(FakeReplyClient(reply)), on_backend_error="raise")
    with pytest.raises(BackendError, match="unexpected reply"):
        await limiter.hit("u", "1/s")


async def test_unexpected_reply_follows_failure_policy() -> None:
    limiter = Limiter(RedisBackend(FakeReplyClient(b"short")), on_backend_error="allow")
    assert (await limiter.hit("u", "1/s")).allowed


def test_from_url_takes_a_clear_pattern() -> None:
    backend = RedisBackend.from_url("redis://localhost:6379/0", clear_pattern="app:*")
    assert backend._clear_pattern == "app:*"
    assert "clear_pattern" not in _kwargs(backend._client, cluster=False)


async def _scripts_sent(**client_kwargs: Any) -> int:
    """Hit a server that never answers a script; count how often it was asked."""
    sent = 0

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal sent
        while header := await reader.readline():
            parts = []
            for _ in range(int(header[1:])):
                size = int((await reader.readline())[1:])
                parts.append((await reader.readexactly(size + 2))[:-2])
            if parts[0] == b"EVALSHA":
                sent += 1
            elif parts[0] == b"HELLO":
                writer.write(b"-ERR unknown command 'HELLO'\r\n")
            else:
                writer.write(b"+OK\r\n")
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    url = f"redis://127.0.0.1:{port}/0?socket_timeout=0.05"
    try:
        async with RedisBackend.from_url(url, **client_kwargs) as backend:
            with pytest.raises(BackendError):
                await Limiter(backend).hit("u", "1/s")
    finally:
        server.close()
    return sent


async def test_from_url_does_not_retry_a_script_whose_reply_was_lost() -> None:
    assert await _scripts_sent() == 1


async def test_from_url_keeps_the_callers_retry() -> None:
    # redis-py 5 retries a timeout only with retry_on_timeout.
    assert await _scripts_sent(retry=Retry(NoBackoff(), 2), retry_on_timeout=True) == 3


def _kwargs(client: Redis | RedisCluster, cluster: bool) -> dict[str, object]:
    if cluster:
        assert isinstance(client, RedisCluster)
        return client.nodes_manager.connection_kwargs
    assert isinstance(client, Redis)
    return client.connection_pool.connection_kwargs


@pytest.mark.parametrize("cluster", [False, True])
@pytest.mark.parametrize(
    ("url", "kwargs", "expected"),
    [
        ("redis://localhost:6379/0", {}, (5.0, 5.0)),
        (
            "redis://localhost:6379/0",
            {"socket_timeout": 1.0, "socket_connect_timeout": 2.0},
            (1.0, 2.0),
        ),
        (
            "redis://localhost:6379/0?socket_timeout=0.25&socket_connect_timeout=0.75",
            {},
            (0.25, 0.75),
        ),
        ("redis://localhost:6379/0", {"socket_timeout": None}, (None, 5.0)),
        (
            "redis://localhost:6379/0",
            {"socket_timeout": None, "socket_connect_timeout": None},
            (None, None),
        ),
    ],
)
def test_from_url_timeouts(
    url: str, kwargs: dict[str, Any], expected: tuple[object, object], cluster: bool
) -> None:
    backend = RedisBackend.from_url(url, cluster=cluster, **kwargs)
    conn = _kwargs(backend._client, cluster)
    assert (conn["socket_timeout"], conn["socket_connect_timeout"]) == expected


@pytest.mark.parametrize("cluster", [False, True])
@pytest.mark.parametrize(
    ("url", "kwargs"),
    [
        ("redis://localhost:6379/0", {"socket_timeout": 0.5}),
        ("redis://localhost:6379/0?socket_timeout=0.5", {}),
    ],
)
def test_from_url_lets_redis_py_derive_the_connect_timeout(
    monkeypatch: pytest.MonkeyPatch, url: str, kwargs: dict[str, Any], cluster: bool
) -> None:
    # redis-py 5 to 7 connects with the caller's socket_timeout unless it is
    # given a connect timeout: a default of 5 s would lengthen it.
    client_class = RedisCluster if cluster else Redis
    from_url = client_class.from_url
    passed: dict[str, Any] = {}

    def spy(url: str, **client_kwargs: Any) -> Redis | RedisCluster:
        passed.update(client_kwargs)
        return from_url(url, **client_kwargs)

    monkeypatch.setattr(client_class, "from_url", spy)
    backend = RedisBackend.from_url(url, cluster=cluster, **kwargs)
    assert _kwargs(backend._client, cluster)["socket_timeout"] == 0.5
    assert "socket_connect_timeout" not in passed


def test_constructor_leaves_user_client_alone() -> None:
    client = Redis(socket_timeout=None, socket_connect_timeout=None)
    backend = RedisBackend(client)
    assert backend._client is client
    conn = client.connection_pool.connection_kwargs
    assert conn["socket_timeout"] is None
    assert conn["socket_connect_timeout"] is None
