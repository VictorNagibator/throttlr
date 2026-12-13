"""Benchmarks: throttlr against `limits`, the library behind slowapi.

Two questions, answered separately:

* **Speed.** How many decisions per second, and how long does one take, for
  each algorithm on each backend, from one coroutine and from many at once.
* **Compound limits.** How much quota requests that were denied use up when
  several rates guard one key. throttlr charges all rates or none; checking
  rates one by one, as code on top of `limits` (slowapi among it) does, charges
  the ones checked before the denying rate.

Run it with::

    uv run python benchmarks/bench.py                           # memory only
    uv run python benchmarks/bench.py --redis redis://localhost:6379/0

The Redis database given is flushed between scenarios: use a disposable one.
Results are printed as Markdown, ready to paste into docs/benchmarks.md.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib.metadata
import os
import platform
import statistics
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass

import limits
import limits.aio.storage
import limits.aio.strategies
from redis.asyncio import Redis

from throttlr import (
    GCRA,
    Algorithm,
    FixedWindow,
    Limiter,
    MemoryBackend,
    SlidingLog,
    SlidingWindow,
    TokenBucket,
)
from throttlr.backends import Backend, RedisBackend

#: One rate limit decision: ``True`` if the request for ``key`` is admitted.
Hit = Callable[[str], Awaitable[bool]]

#: Per-key rate of the speed scenarios. With the default 20,000 requests spread
#: over ``KEYS`` keys most are denied, so both decision paths are measured.
RATE = "50/minute"
#: Compound rate of the speed scenarios.
COMPOUND = "50/minute; 1000/hour"
KEYS = 200


# ----------------------------------------------------------------------
# Contenders
# ----------------------------------------------------------------------
@dataclass(frozen=True)
class ThrottlrContender:
    """throttlr with one algorithm; a compound limit is one atomic call."""

    name: str
    algorithm: type[Algorithm]

    @contextlib.asynccontextmanager
    async def __call__(self, redis_url: str | None, compound: bool) -> AsyncIterator[Hit]:
        """Yield a hit function backed by memory or by Redis."""
        backend: Backend
        if redis_url is None:
            backend = MemoryBackend()
        else:
            backend = RedisBackend.from_url(redis_url, max_connections=64)
        limiter = Limiter(backend, self.algorithm())
        spec = COMPOUND if compound else RATE

        async def hit(key: str) -> bool:
            return (await limiter.hit(key, spec)).allowed

        try:
            yield hit
        finally:
            if isinstance(backend, RedisBackend):
                await backend.aclose()


@dataclass(frozen=True)
class LimitsContender:
    """`limits` with one strategy; a compound limit is checked rate by rate.

    The rates are hit in the order given and the check stops at the first
    denial, the way slowapi evaluates the limits of a route.
    """

    name: str
    strategy: type[limits.aio.strategies.RateLimiter]

    @contextlib.asynccontextmanager
    async def __call__(self, redis_url: str | None, compound: bool) -> AsyncIterator[Hit]:
        """Yield a hit function backed by memory or by Redis (redis-py, like throttlr)."""
        storage: limits.aio.storage.Storage
        if redis_url is None:
            storage = limits.aio.storage.MemoryStorage()
        else:
            storage = limits.aio.storage.RedisStorage(
                redis_url.replace("redis://", "async+redis://", 1),
                implementation="redispy",
                max_connections=64,
            )
        strategy = self.strategy(storage)
        items = [limits.parse(rate) for rate in (COMPOUND if compound else RATE).split(";")]

        async def hit(key: str) -> bool:
            for item in items:
                if not await strategy.hit(item, key):
                    return False
            return True

        yield hit


CONTENDERS: tuple[ThrottlrContender | LimitsContender, ...] = (
    ThrottlrContender("throttlr TokenBucket", TokenBucket),
    ThrottlrContender("throttlr GCRA", GCRA),
    ThrottlrContender("throttlr FixedWindow", FixedWindow),
    ThrottlrContender("throttlr SlidingWindow", SlidingWindow),
    ThrottlrContender("throttlr SlidingLog", SlidingLog),
    LimitsContender("limits FixedWindow", limits.aio.strategies.FixedWindowRateLimiter),
    LimitsContender(
        "limits SlidingWindowCounter", limits.aio.strategies.SlidingWindowCounterRateLimiter
    ),
    LimitsContender("limits MovingWindow", limits.aio.strategies.MovingWindowRateLimiter),
)


# ----------------------------------------------------------------------
# Speed
# ----------------------------------------------------------------------
@dataclass(frozen=True)
class Measurement:
    """One timed run."""

    ops_per_second: float
    p50_us: float
    p99_us: float
    admitted: float


async def measure(hit: Hit, ops: int, concurrency: int) -> Measurement:
    """Send ``ops`` requests over ``KEYS`` keys from ``concurrency`` coroutines."""
    latencies: list[int] = []
    admitted = 0
    counter = iter(range(ops))

    async def worker() -> None:
        nonlocal admitted
        for i in counter:
            key = f"user:{i % KEYS}"
            start = time.perf_counter_ns()
            allowed = await hit(key)
            latencies.append(time.perf_counter_ns() - start)
            admitted += allowed

    start = time.perf_counter()
    await asyncio.gather(*(worker() for _ in range(concurrency)))
    elapsed = time.perf_counter() - start
    quantiles = statistics.quantiles(latencies, n=100)
    return Measurement(
        ops_per_second=ops / elapsed,
        p50_us=quantiles[49] / 1000,
        p99_us=quantiles[98] / 1000,
        admitted=admitted / ops,
    )


async def flush(redis_url: str | None) -> None:
    """Empty the Redis database, so every scenario starts from the same state."""
    if redis_url is not None:
        client = Redis.from_url(redis_url)
        try:
            await client.flushdb()
        finally:
            await client.aclose()


async def run_speed(
    redis_url: str | None, ops: int, concurrency: int, compound: bool, repeats: int
) -> list[tuple[str, Measurement]]:
    """Measure every contender; keep the run with the median throughput."""
    rows = []
    for contender in CONTENDERS:
        runs = []
        for _ in range(repeats):
            await flush(redis_url)
            async with contender(redis_url, compound) as hit:
                await measure(hit, min(ops, 2_000), concurrency)  # warm up
                runs.append(await measure(hit, ops, concurrency))
        runs.sort(key=lambda m: m.ops_per_second)
        rows.append((contender.name, runs[len(runs) // 2]))
    return rows


def speed_table(rows: Sequence[tuple[str, Measurement]]) -> str:
    """Render measurements as a Markdown table."""
    lines = [
        "| Contender | Decisions/s | p50 | p99 | Admitted |",
        "|---|---:|---:|---:|---:|",
    ]
    lines += [
        f"| {name} | {m.ops_per_second:,.0f} | {m.p50_us:,.0f} µs | {m.p99_us:,.0f} µs "
        f"| {m.admitted:.0%} |"
        for name, m in rows
    ]
    return "\n".join(lines)


# ----------------------------------------------------------------------
# Compound limits: quota used up by denied requests
# ----------------------------------------------------------------------
async def run_compound() -> str:
    """A burst against a compound limit, in both declaration orders, in memory.

    Both libraries use a fixed window here, so the only difference left is how
    the rates are combined. The interesting number is the *hourly* quota the
    burst leaves: only 10 requests got through, so 40 of 50 should remain.
    """
    burst = 100
    lines = [
        f"A burst of {burst} requests from one client against `10/minute` and "
        "`50/hour`, both with a fixed window. 10 are admitted, so 40 of the "
        "hourly quota should be left.\n",
        "| Library | Rates, in the order checked | Admitted | Hourly quota left |",
        "|---|---|---:|---:|",
    ]
    for spec in ("10/minute; 50/hour", "50/hour; 10/minute"):
        limiter = Limiter(MemoryBackend(), FixedWindow())
        admitted = sum([(await limiter.hit("client", spec)).allowed for _ in range(burst)])
        # The hourly rate alone, under the same storage key: a hit of cost 1
        # reports what is left after it.
        probe = await limiter.hit("client", "50/hour")
        left = probe.remaining + 1 if probe.allowed else 0
        lines.append(f"| throttlr | `{spec}` | {admitted} | {left} |")

        strategy = limits.aio.strategies.FixedWindowRateLimiter(limits.aio.storage.MemoryStorage())
        items = [limits.parse(rate) for rate in spec.split(";")]
        admitted = 0
        for _ in range(burst):
            for item in items:
                if not await strategy.hit(item, "client"):
                    break
            else:
                admitted += 1
        stats = await strategy.get_window_stats(limits.parse("50/hour"), "client")
        lines.append(f"| limits | `{spec}` | {admitted} | {stats.remaining} |")
    return "\n".join(lines)


# ----------------------------------------------------------------------
# Report
# ----------------------------------------------------------------------
def environment() -> str:
    """Describe where the numbers come from."""
    versions = ", ".join(
        f"{package} {importlib.metadata.version(package)}"
        for package in ("throttlr", "limits", "redis")
    )
    return (
        f"Python {platform.python_version()} on {platform.system()} {platform.machine()}, "
        f"{os.cpu_count()} CPUs; {versions}."
    )


async def main() -> None:
    """Run the benchmarks and print the report."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--redis", metavar="URL", help="also benchmark against this Redis")
    parser.add_argument("--ops", type=int, default=20_000, help="requests per run")
    parser.add_argument(
        "--concurrency", type=int, default=64, help="coroutines in the concurrent runs"
    )
    parser.add_argument(
        "--repeats", type=int, default=3, help="runs per scenario; the median is kept"
    )
    args = parser.parse_args()

    backends: list[tuple[str, str | None]] = [("memory", None)]
    if args.redis:
        backends.append(("Redis", args.redis))

    print(f"<!-- {environment()} -->\n")
    for backend_name, url in backends:
        for compound in (False, True):
            for concurrency in (1, args.concurrency):
                rate = COMPOUND if compound else RATE
                print(
                    f"### {backend_name}, `{rate}`, "
                    f"{'1 coroutine' if concurrency == 1 else f'{concurrency} coroutines'}\n"
                )
                rows = await run_speed(url, args.ops, concurrency, compound, args.repeats)
                print(speed_table(rows) + "\n", flush=True)
    print("### Compound limits\n")
    print(await run_compound())


if __name__ == "__main__":
    asyncio.run(main())
