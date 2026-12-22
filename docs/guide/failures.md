# Backend failures

When Redis is unreachable, the limiter cannot count. There is no right
default for that moment: a login endpoint should refuse requests it cannot
count, while a public catalogue should keep serving them. So the choice is
explicit, per limiter.

## The failure policy

```python
from throttlr import CircuitBreaker, Limiter
from throttlr.backends import RedisBackend

backend = RedisBackend.from_url("redis://localhost:6379/0", socket_timeout=0.5)
breaker = CircuitBreaker(failure_threshold=5, recovery_timeout=10.0)

catalogue = Limiter(backend, on_backend_error="allow", breaker=breaker)  # fail open
login = Limiter(backend, on_backend_error="deny", breaker=breaker)  # fail closed
```

`on_backend_error` takes one of three values:

| Value | When the backend fails |
|---|---|
| `"raise"` (default) | [`BackendError`][throttlr.BackendError] propagates to the caller. |
| `"allow"` | The request is admitted (fail open): availability over strictness. |
| `"deny"` | The request is refused (fail closed): strictness over availability. |

With `"allow"` or `"deny"`, the result has `degraded=True`. Its quota is
unknown, so `remaining` and `reset_after` are `0` and the HTTP integrations
send no quota headers. A degraded denial behaves like any other: `enforce()`
raises `RateLimitExceeded` and the integrations answer `429` with
`Retry-After`, set to when the breaker will next try the backend.

Each absorbed failure is logged at `WARNING` to the `throttlr.failure` logger,
with the traceback.

!!! tip "Set a short socket timeout"
    The policy only acts once redis-py gives up. `from_url` therefore sets
    `socket_timeout` and `socket_connect_timeout` to 5 seconds unless you pass
    them (as keywords or in the URL, e.g. `?socket_timeout=0.5`); `None` for
    both disables them. If you set only `socket_timeout`, redis-py chooses the
    connect timeout: the same value before version 8, 5 seconds since. Five
    seconds is a long time to hold a request, so shorter values (a few hundred
    milliseconds) for both are still advisable. A client you build yourself and
    pass to `RedisBackend(...)` is used as is: set the timeouts on it.

!!! warning "Turn off retries on a client you build yourself"
    Since redis-py 6, `Redis(host=...)` retries a failed command by default (10
    times in 8.2, with growing pauses). The failure policy then waits for all
    the retries, and if only the reply was lost, each one charges the request
    again. `from_url` does not retry. For your own client, say so:

    ```python
    from redis.asyncio import Redis
    from redis.asyncio.retry import Retry
    from redis.backoff import NoBackoff

    client = Redis(host="localhost", socket_timeout=0.5, retry=Retry(NoBackoff(), 0))
    ```

## The circuit breaker

When Redis is down, every request that still tries it waits for a timeout,
piles up, and adds load to a server that is trying to come back. Every
limiter therefore has a [`CircuitBreaker`][throttlr.CircuitBreaker]:

```text
closed --(threshold failures)--> open --(cooldown)--> half-open (one probe)
  ^                                ^                        |
  +----------- probe succeeded ----+---- probe failed ------+
```

- After `failure_threshold` consecutive failures (5 by default) the circuit
  **opens**: calls fail at once with
  [`CircuitOpenError`][throttlr.CircuitOpenError], a subclass of
  `BackendError`, without touching the backend. The failure policy handles it
  like any other failure.
- After `recovery_timeout` seconds (10 by default), one call is let through
  as a **probe**. Its success closes the circuit; its failure opens it for
  another cooldown.

The breaker's state lives in the process: each process judges for itself
whether it can reach the backend. Limiters that share a backend should share a
breaker, as in the example above, so they react to an outage together.
`breaker.state` tells where it stands, for health checks and metrics.

!!! tip "Keep blocked clients blocked"
    With a [deny-cache](deny-cache.md), clients that were already denied
    before the outage stay denied, with their real `retry_after`, even under
    `"allow"`: the cache answers before the backend is tried.

## Reservations during an outage

A reservation admitted by the `"allow"` policy charged nothing, so its
`commit()` does nothing. A `commit()` that itself fails always raises
`BackendError`: the policy decides admissions, and a commit is not one. The
reservation stays open, but a retry may apply the correction twice: see
[Reservations](reservations.md#how-the-correction-works).
