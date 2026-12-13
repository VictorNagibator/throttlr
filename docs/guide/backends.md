# Backends

A backend stores the state of every limit and applies each algorithm's
transition atomically. throttlr ships two.

## In memory

[`MemoryBackend`][throttlr.backends.MemoryBackend] is the default: `Limiter()`
creates one. State lives in a dictionary of the process, so every worker
process has its own limits.

Use it for a single process, for limits that are per process on purpose (such
as protecting a local resource), and in tests. It is safe across coroutines
and threads, and expired entries are dropped automatically: lazily when read,
and in a full sweep every `sweep_every` calls (10,000 by default), so keys
that are never seen again, such as one-off IP addresses, do not leak memory.

## Redis and Valkey

[`RedisBackend`][throttlr.backends.RedisBackend] shares limits between
processes and hosts. It needs the `redis` extra
(`pip install "throttlr[redis]"`) and Redis 6.2 or newer; CI also runs the
test suite against Valkey 8.

```python
from throttlr import Limiter
from throttlr.backends import RedisBackend

backend = RedisBackend.from_url("redis://localhost:6379/0", socket_timeout=0.5)
limiter = Limiter(backend)
...
await backend.aclose()
```

`from_url` passes extra keyword arguments to redis-py, so timeouts, TLS
(`rediss://`) and pool sizes are configured there. To reuse a client you
already have, pass it to `RedisBackend(client)`; `aclose()` then leaves it
open. The backend is also an async context manager.

What the backend guarantees:

**One round trip per call.** Each `hit`, `enforce` or reservation runs one
Lua script that reads, decides and writes every rate of the call, so a compound
limit is atomic across all its rates and concurrent requests cannot race.
Scripts are sent with `EVALSHA` and reloaded automatically after a restart or
failover.

**Server time.** Scripts read time with Redis's `TIME` command instead of
trusting the clock of each app host. A host whose clock runs 30 seconds
behind would otherwise get a bigger quota (design note
[D5](../design.md#d5-server-side-time-for-distributed-backends)).

**State expires.** Each key is written with an expiry, the time after which
the limit is fully replenished anyway, so idle keys cost nothing.

**Failures are `BackendError`.** Any redis-py error becomes a
[`BackendError`][throttlr.BackendError]. What the limiter does with it is up
to you: see [Backend failures](failures.md).

### Connection pools

redis-py's default pool raises "Too many connections" once it is exhausted.
Under high concurrency use a blocking pool, which makes callers wait for a
free connection instead:

```python
from redis.asyncio import BlockingConnectionPool, Redis

pool = BlockingConnectionPool.from_url(url, max_connections=50, timeout=1)
backend = RedisBackend(Redis(connection_pool=pool))
```

### Clearing state

`await backend.clear()` deletes every key matching `clear_pattern`
(`"throttlr:*"` by default, matching the default limiter prefix) with `SCAN`
and `UNLINK`, so it never blocks Redis. If you change the limiter's `prefix`,
change `clear_pattern` too.

!!! note "Redis Cluster"
    Storage keys already carry a hash tag (`throttlr:{user:42}:...`), so all
    rates of one key land in the same slot. Cluster support itself is on the
    [roadmap](https://github.com/VictorNagibator/throttlr#roadmap).

## Your own backend

A backend is anything that implements the [`Backend`][throttlr.backends.Backend]
protocol: `apply` evaluates a list of checks atomically and commits them all
or none, `adjust` corrects an earlier charge for reservations, `clear` deletes
everything.
