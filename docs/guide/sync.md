# Synchronous code

Flask and Django views, Celery tasks, scripts and CLI tools usually have no
event loop. [`SyncLimiter`][throttlr.sync.SyncLimiter] gives them the same
limiter through blocking methods:

```python
from throttlr import Limiter, RateLimitExceeded, SyncLimiter

limiter = SyncLimiter(Limiter())  # wraps an ordinary limiter

result = limiter.hit("user:42", "10/second; 1000/day")
limiter.enforce("user:42", "10/second")  # raises RateLimitExceeded
quota = limiter.peek("user:42", "1000/day")  # consumes nothing
limiter.reset("user:42", "10/second; 1000/day")


@limiter.limit("5/minute", key=lambda email: f"login:{email}")
def send_login_code(email: str) -> None: ...


with limiter.reserve("team:7", "200000/minute", cost=4_000) as reservation:
    response = client.complete(prompt)
    reservation.commit(response.usage.total_tokens)
```

Everything the wrapped [`Limiter`][throttlr.Limiter] is configured with
applies: algorithm, prefix, shadow mode, failure policy, circuit breaker,
hooks and deny-cache. The methods raise the same exceptions. A sync limiter
is safe to share between threads.

## How calls run

- With the **memory backend** a call runs directly in the calling thread. The
  memory backend never waits for anything, so no event loop is needed and the
  overhead is negligible.
- With **any other backend**, such as Redis, the sync limiter starts an event
  loop in a background thread on first use. Each call hands its work to that
  loop and blocks until it is done, which costs about one thread switch on
  top of the Redis round trip. One loop serves every thread of the process,
  so a threaded server shares one connection pool.

```python
from throttlr import Limiter, SyncLimiter
from throttlr.backends import RedisBackend

limiter = SyncLimiter(Limiter(RedisBackend.from_url("redis://localhost:6379/0")))
...
limiter.close()  # on shutdown: closes the backend and stops the loop thread
```

`close()` never leaves a thread blocked. Calls still in flight on other
threads are cancelled and raise `RuntimeError("the SyncLimiter was closed
...")`; let them finish first if you need their results. `close()` waits at
most `timeout` seconds (default 5) for the backend's `aclose()` and for the
cancelled calls to wind down. A closed limiter can be used again: it starts a
new loop.

!!! warning "Give a sync limiter its own backend"
    An asyncio Redis client belongs to the event loop it first ran on. Do not
    use the backend of a sync limiter from async code too: create a second
    `RedisBackend` for that.

!!! note "Forking servers"
    A process forked after the loop thread has started (a Gunicorn worker with
    `--preload`, for example) starts a loop of its own on first use, but Redis
    connections opened before the fork belong to the parent. Make the first
    call after forking, or create the limiter in the worker.

Hooks run on the loop thread (or the calling thread, with the memory
backend). A hook must not call back into the same sync limiter: that raises
`RuntimeError` rather than deadlocking.
