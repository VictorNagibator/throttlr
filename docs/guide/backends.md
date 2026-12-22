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
test suite against Valkey 8 and a three-node Redis Cluster.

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
and `UNLINK`, so it never blocks Redis. A limiter with another `prefix`
writes keys the default pattern does not match, so pass its pattern explicitly:

```python
backend = RedisBackend.from_url("redis://localhost:6379/0", clear_pattern="billing:*")
limiter = Limiter(backend, prefix="billing")
```

The same goes for a shadow limiter with its own prefix that shares the
backend: `clear()` leaves its keys alone unless the pattern covers them.

### Redis Cluster

Pass `cluster=True` with the address of any node, or give the backend a
`redis.asyncio.RedisCluster` client:

```python
backend = RedisBackend.from_url("redis://node-1:6379", cluster=True)

# or, with a client you configure yourself:
from redis.asyncio import RedisCluster

backend = RedisBackend(RedisCluster.from_url("redis://node-1:6379"))
```

Everything works as on a single server, including atomic compound limits.
The limiter puts the key in a hash tag (`throttlr:{user:42}:10/s`,
`throttlr:{user:42}:1000/d`), so every rate of one key lives in the same slot,
on the same node, and one script still decides them all. Different keys
spread over the whole cluster. `clear()` scans every primary.

Two things follow from the hash tag:

- **Keys must not start with `}`.** That would make an empty hash tag, and
  Redis would hash each storage key whole, scattering the rates of one call
  over several slots. The limiter raises `ValueError` for such keys, with
  every backend, so a key that works in development also works on a cluster.
- **One key is one slot.** All traffic for `user:42` goes to one node. That
  is what makes compound limits atomic, and it is rarely a problem: a single
  Redis node handles far more requests per second than one client should be
  allowed.

During resharding, redis-py follows `MOVED` and `ASK` redirections and
retries `TRYAGAIN`; requests that still fail become `BackendError` and go to
your [failure policy](failures.md).

## Your own backend

A backend is anything that implements the [`Backend`][throttlr.backends.Backend]
protocol: `apply` evaluates a list of checks atomically and commits them all
or none, `adjust` corrects an earlier charge for reservations, `peek`
evaluates without writing (build each result with
[`peek_result`][throttlr.backends.base.peek_result]), `reset` deletes given
keys, and `clear` deletes everything.
