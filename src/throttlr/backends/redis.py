"""Redis backend: one limit shared by every process and host.

Requires the ``redis`` extra: ``pip install "throttlr[redis]"``.

Each algorithm has a Lua script (see the ``lua/`` folder) that evaluates *all*
rates of a request and commits them all-or-nothing inside Redis. One request
to the limiter is therefore exactly one round-trip (``EVALSHA``), and Redis'
single-threaded script execution rules out races between concurrent clients.

Supported servers: Redis 6+ and compatible forks (Valkey, KeyDB, Dragonfly
with Lua enabled). The scripts read ``TIME``, which needs script effects
replication: the default since Redis 5.

Redis Cluster works too, with a ``redis.asyncio.RedisCluster`` client: the
limiter puts the caller's key in a hash tag (``throttlr:{user:42}:...``), so
every rate of one call lives in the same slot and one script still decides
them all atomically.
"""

from __future__ import annotations

import hashlib
import math
import struct
from collections.abc import Sequence
from importlib.resources import files
from types import TracebackType
from typing import Any, NamedTuple
from urllib.parse import parse_qs, urlsplit

from redis.asyncio import Redis, RedisCluster
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.client import NEVER_DECODE
from redis.exceptions import NoScriptError, RedisClusterException, RedisError

from throttlr.algorithms.base import Algorithm
from throttlr.backends.base import Check, Outcome
from throttlr.clock import Clock
from throttlr.exceptions import BackendError
from throttlr.result import RateLimitResult

__all__ = ["RedisBackend"]

# Algorithm name -> Lua file. The name doubles as the storage key component,
# so a script can never be run against state written by another algorithm.
_SCRIPTS = {
    "fixed_window": "fixed_window.lua",
    "gcra": "gcra.lua",
    "sliding_log": "sliding_log.lua",
    "sliding_window": "sliding_window.lua",
    "token_bucket": "token_bucket.lua",
}

# Everything redis-py raises for a failed call. Cluster client errors such as
# "all keys must map to the same key slot" do not derive from RedisError.
_REDIS_ERRORS = (RedisError, RedisClusterException)

# Values returned per check by _main.lua.
_FIELDS_PER_CHECK = 4

# Modes of _main.lua.
_MODE_HIT, _MODE_ADJUST, _MODE_PEEK = 0.0, 1.0, 2.0

# Numbers cross the wire as packed little-endian doubles, both ways: exact,
# and much cheaper than formatting and parsing text with 17 significant
# digits, inside Redis and here. NaN stands for "absent".
_ABSENT = math.nan


class _Script(NamedTuple):
    sha: str
    source: str


def _load_script_source(algorithm_name: str) -> str:
    """Assemble the full script: algorithm-specific ``evaluate`` + shared driver."""
    lua = files("throttlr.backends") / "lua"
    algorithm_part = (lua / _SCRIPTS[algorithm_name]).read_text(encoding="utf-8")
    driver = (lua / "_main.lua").read_text(encoding="utf-8")
    return f"{algorithm_part}\n{driver}"


_DEFAULT_TIMEOUT = 5.0  # seconds; what redis-py 8.2 uses

# Options of redis-py that control how a failed command is retried.
_RETRY_OPTIONS = frozenset({"retry", "retry_on_timeout", "retry_on_error"})


class RedisBackend:
    """Distributed storage on Redis.

    Args:
        client: A ``redis.asyncio.Redis`` client, or a
            ``redis.asyncio.RedisCluster`` client for Redis Cluster. The
            backend does not close a client it was given; the caller owns it.
        clock: **For tests only.** When set, the scripts use this clock instead
            of the Redis server time, which makes Redis decisions reproducible
            and comparable with :class:`~throttlr.backends.MemoryBackend`.
            Never set it in production: server time is what protects against
            clock skew between hosts.
        clear_pattern: Keys deleted by :meth:`clear`, as a Redis ``SCAN``
            glob. The default matches the default :class:`~throttlr.Limiter`
            prefix. A limiter with another prefix writes keys this pattern
            does not match: pass ``f"{limiter.prefix}:*"`` for it.

    Example:
        .. code-block:: python

            backend = RedisBackend.from_url("redis://localhost:6379/0")
            limiter = Limiter(backend)
            ...
            await backend.aclose()

    Example:
        Redis Cluster, from the address of any node:

        .. code-block:: python

            backend = RedisBackend.from_url("redis://node-1:6379", cluster=True)

    Note:
        Under high concurrency use a ``BlockingConnectionPool``. redis-py's
        default pool raises "Too many connections" once it is exhausted, while
        a blocking pool makes callers wait for a free connection:

        .. code-block:: python

            from redis.asyncio import BlockingConnectionPool, Redis

            pool = BlockingConnectionPool.from_url(url, max_connections=50, timeout=1)
            backend = RedisBackend(Redis(connection_pool=pool))

    Warning:
        ``Redis(host=...)`` retries failed commands by default since redis-py 6
        (10 times in 8.2). If only the *reply* was lost, each retry charges the
        request again, and during an outage the failure policy waits for all
        of them. Turn it off for a client you build this way:
        ``Redis(host=..., retry=Retry(NoBackoff(), 0))``. :meth:`from_url` and
        a client built from a connection pool do not retry.
    """

    __slots__ = ("_clear_pattern", "_client", "_clock", "_owns_client", "_scripts")

    def __init__(
        self,
        client: Redis | RedisCluster,
        *,
        clock: Clock | None = None,
        clear_pattern: str = "throttlr:*",
    ) -> None:
        self._client = client
        self._clock = clock
        self._clear_pattern = clear_pattern
        self._owns_client = False
        # Assembled lazily, once per algorithm. Calls send EVALSHA and fall
        # back to EVAL (which loads the script) if Redis answers NOSCRIPT,
        # e.g. after a restart or failover.
        self._scripts: dict[str, _Script] = {}

    @classmethod
    def from_url(
        cls,
        url: str,
        *,
        cluster: bool = False,
        clock: Clock | None = None,
        clear_pattern: str = "throttlr:*",
        **client_kwargs: Any,  # noqa: ANN401 - forwarded verbatim to redis-py
    ) -> RedisBackend:
        """Create a backend with its own client; :meth:`aclose` will close it.

        Args:
            url: Redis URL, e.g. ``redis://localhost:6379/0`` or ``rediss://...`` for TLS.
                For a cluster, the address of any node: the client discovers
                the others.
            cluster: Connect to Redis Cluster with a ``RedisCluster`` client.
            clock: See the class docstring. Tests only.
            clear_pattern: See the class docstring.
            **client_kwargs: Passed to ``Redis.from_url`` or
                ``RedisCluster.from_url`` (timeouts, pool size, ...).
                ``socket_timeout`` and ``socket_connect_timeout`` default to
                5 seconds, because redis-py 5 to 7 has none and a server that
                never answers would hang requests forever, so the failure
                policy and the circuit breaker would never act. Set them in
                the URL (``?socket_timeout=0.5``, which redis-py gives
                precedence over keyword arguments) or as keywords. With only
                ``socket_timeout`` set, redis-py chooses the connect timeout:
                the same value before version 8, its own 5 seconds since.
                ``None`` for both disables them.
                Failed commands are not retried, unless you pass ``retry``,
                ``retry_on_error`` or ``retry_on_timeout``: see the warning in
                the class docstring. A cluster client keeps redis-py's own
                retries, which it needs to follow a failover.
        """
        # redis-py applies URL query options over keyword arguments, so a
        # default here never overrides an explicit value in the URL.
        in_url = parse_qs(urlsplit(url).query)
        if "socket_timeout" not in in_url and client_kwargs.get("socket_timeout") is None:
            # Not with a socket_timeout of the caller's: redis-py 5 to 7 uses
            # it for connecting too, and 5 s here would silently replace it.
            client_kwargs.setdefault("socket_connect_timeout", _DEFAULT_TIMEOUT)
        client_kwargs.setdefault("socket_timeout", _DEFAULT_TIMEOUT)
        if not cluster and _RETRY_OPTIONS.isdisjoint([*client_kwargs, *in_url]):
            # What redis-py does here today, but its default for Redis(...) has
            # changed before, and a retried script may charge twice.
            client_kwargs["retry"] = Retry(NoBackoff(), 0)
        client: Redis | RedisCluster = (
            RedisCluster.from_url(url, **client_kwargs)
            if cluster
            else Redis.from_url(url, **client_kwargs)
        )
        backend = cls(client, clock=clock, clear_pattern=clear_pattern)
        backend._owns_client = True
        return backend

    async def apply(
        self,
        algorithm: Algorithm,
        checks: Sequence[Check],
        cost: int,
    ) -> Outcome:
        """Evaluate and commit all checks atomically in a single script call.

        Raises:
            ValueError: If the algorithm has no Redis implementation.
            BackendError: If Redis is unreachable or returns an error.
        """
        return await self._run(algorithm, checks, cost, _MODE_HIT)

    async def peek(
        self,
        algorithm: Algorithm,
        checks: Sequence[Check],
        cost: int,
    ) -> Outcome:
        """Evaluate all checks in a single script call, writing nothing.

        Raises:
            ValueError: If the algorithm has no Redis implementation.
            BackendError: If Redis is unreachable or returns an error.
        """
        return await self._run(algorithm, checks, cost, _MODE_PEEK)

    async def adjust(
        self,
        algorithm: Algorithm,
        checks: Sequence[Check],
        delta: int,
        charged_at: float,
    ) -> Outcome:
        """Apply a correction to every check atomically in a single script call.

        Raises:
            ValueError: If the algorithm has no Redis implementation.
            BackendError: If Redis is unreachable or returns an error.
        """
        return await self._run(algorithm, checks, delta, _MODE_ADJUST, charged_at)

    async def reset(self, keys: Sequence[str]) -> None:
        """Delete the given keys with one ``UNLINK``.

        The limiter passes the keys of one call, which share a hash tag, so
        this works on Redis Cluster too.

        Raises:
            BackendError: If Redis is unreachable or returns an error.
        """
        if not keys:
            return
        try:
            await self._client.unlink(*keys)
        except _REDIS_ERRORS as exc:
            raise BackendError(f"failed to reset Redis keys: {exc}") from exc

    async def clear(self) -> None:
        """Delete every key matching ``clear_pattern``.

        Uses ``SCAN`` + ``UNLINK`` in batches rather than ``KEYS`` + ``DEL``, so
        it never blocks Redis, even with millions of keys. On a cluster it
        scans every primary.
        """
        try:
            batch: list[Any] = []
            async for key in self._client.scan_iter(match=self._clear_pattern, count=500):
                batch.append(key)
                if len(batch) >= 500:
                    await self._client.unlink(*batch)
                    batch.clear()
            if batch:
                await self._client.unlink(*batch)
        except _REDIS_ERRORS as exc:
            raise BackendError(f"failed to clear Redis keys: {exc}") from exc

    async def aclose(self) -> None:
        """Close the client if this backend created it (see :meth:`from_url`)."""
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> RedisBackend:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------
    async def _run(
        self,
        algorithm: Algorithm,
        checks: Sequence[Check],
        amount: int,
        mode: float,
        charged_at: float = _ABSENT,
    ) -> Outcome:
        """Call the algorithm's script in ``mode`` (hit, adjust or peek)."""
        script = self._script(algorithm)
        keys = [check.key for check in checks]
        now = _ABSENT if self._clock is None else self._clock.now()
        numbers = [float(amount), now, mode, charged_at]
        for check in checks:
            numbers += [check.rate.limit, check.rate.period]
        args = struct.pack(f"<{len(numbers)}d", *numbers)

        try:
            try:
                reply = await self._eval("EVALSHA", script.sha, keys, args)
            except NoScriptError:
                reply = await self._eval("EVAL", script.source, keys, args)
        except _REDIS_ERRORS as exc:
            raise BackendError(f"Redis script for {algorithm.name!r} failed: {exc}") from exc

        # A reply of the wrong shape (a proxy or fork that mangles binary
        # replies, a stale script under our SHA) is a backend failure like any
        # other, so the limiter's failure policy must apply to it.
        try:
            values = struct.unpack(f"<{_FIELDS_PER_CHECK * len(checks) + 1}d", reply)
        except (struct.error, TypeError) as exc:
            raise BackendError(
                f"Redis script for {algorithm.name!r} returned an unexpected reply: {reply!r:.80}"
            ) from exc
        results = [
            self._parse(values, i * _FIELDS_PER_CHECK, check) for i, check in enumerate(checks)
        ]
        # The script appends the time it evaluated at, after the per-check values.
        return Outcome(results, values[-1])

    async def _eval(self, command: str, script: str, keys: list[str], args: bytes) -> bytes:
        """Send EVAL or EVALSHA and return the raw reply.

        The reply is binary, so it must never be decoded, even when the client
        was created with ``decode_responses=True``.
        """
        # evalsha() takes no options, so the generic (untyped) entry point it
        # wraps is called directly to pass NEVER_DECODE.
        reply: bytes = await self._client.execute_command(
            command, script, len(keys), *keys, args, **{NEVER_DECODE: True}
        )
        return reply

    def _script(self, algorithm: Algorithm) -> _Script:
        """Return the script for ``algorithm``, assembling it on first use."""
        script = self._scripts.get(algorithm.name)
        if script is None:
            if algorithm.name not in _SCRIPTS:
                raise ValueError(
                    f"algorithm {algorithm.name!r} is not supported by RedisBackend; "
                    f"supported: {', '.join(sorted(_SCRIPTS))}"
                )
            source = _load_script_source(algorithm.name)
            # SHA-1 is how Redis names scripts (EVALSHA), not a security measure.
            sha = hashlib.sha1(source.encode(), usedforsecurity=False).hexdigest()
            script = _Script(sha, source)
            self._scripts[algorithm.name] = script
        return script

    @staticmethod
    def _parse(values: Sequence[float], offset: int, check: Check) -> RateLimitResult:
        """Turn one check's slice of the unpacked script reply into a result."""
        allowed, remaining, reset_after, retry_after = values[offset : offset + _FIELDS_PER_CHECK]
        return RateLimitResult(
            allowed=allowed == 1,
            limit=check.rate.limit,
            remaining=int(remaining),
            reset_after=reset_after,
            retry_after=retry_after,
            rate=check.rate,
        )

    def __repr__(self) -> str:
        server_time = "server" if self._clock is None else repr(self._clock)
        return f"RedisBackend(client={self._client!r}, time={server_time})"
