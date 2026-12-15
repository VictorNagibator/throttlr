# Getting started

## Install

throttlr needs Python 3.10 or newer. The core has no dependencies; Redis and
the web framework integrations are extras.

=== "pip"

    ```bash
    pip install throttlr            # in-process limits only
    pip install "throttlr[redis]"   # shared limits in Redis or Valkey
    pip install "throttlr[fastapi]" # FastAPI / Starlette integration
    ```

=== "uv"

    ```bash
    uv add throttlr
    uv add "throttlr[redis]"
    uv add "throttlr[fastapi]"
    ```

## Your first limit

A [`Limiter`][throttlr.Limiter] checks and consumes limits. Without arguments
it keeps its state in memory and uses the token bucket algorithm.

```python
import asyncio
from throttlr import Limiter

limiter = Limiter()


async def main() -> None:
    for _ in range(3):
        result = await limiter.hit("user:42", "2/minute")
        print(result.allowed, result.remaining, f"{result.retry_after:.0f}s")


asyncio.run(main())
# True 1 0s
# True 0 0s
# False 0 30s
```

Every call takes:

- a **key**, saying *who* is limited: a user id, an IP address, an API key;
- one or more **rates**, saying *how much* is allowed: `"2/minute"`,
  `"100 per 5 min"`, `"10/s; 1000/day"` (see [Rates](guide/rates.md));
- optionally a **cost**, for limits that are not counted in requests, such as
  LLM tokens: `await limiter.hit("team:7", "200000/minute", cost=4_000)`.

[`hit()`][throttlr.Limiter.hit] never raises on denial. It returns a
[`RateLimitResult`][throttlr.RateLimitResult]: `allowed`, `remaining`,
`retry_after` (seconds until a request of the same cost would pass) and
`reset_after` (seconds until the limit is fully replenished).

## Raise instead of checking

[`enforce()`][throttlr.Limiter.enforce] raises
[`RateLimitExceeded`][throttlr.RateLimitExceeded] on denial; the exception
carries the result:

```python
from throttlr import RateLimitExceeded

try:
    await limiter.enforce("user:42", "2/minute")
except RateLimitExceeded as exc:
    print(f"slow down, retry in {exc.result.retry_after:.0f}s")
```

## Look without consuming, start over

[`peek()`][throttlr.Limiter.peek] reports a limit without charging anything,
e.g. for a `/quota` endpoint. `remaining` is what is left right now, and
`allowed` says whether a `hit()` of the same cost would pass:

```python
quota = await limiter.peek("user:42", "2/minute")
print(quota.remaining)  # 2 on a fresh limit; a hit() would report 1
```

[`reset()`][throttlr.Limiter.reset] forgets what a key has consumed, e.g. the
failed attempts of a user who has just logged in:

```python
await limiter.reset(f"login:{email}", "5/minute")
```

## Limit a function

The [`limit`][throttlr.Limiter.limit] decorator enforces a limit on every
call of an async function. `key` receives the function's arguments:

```python
@limiter.limit("5/minute", key=lambda email: f"login:{email}")
async def send_login_code(email: str) -> None: ...
```

Rate strings are parsed when the function is decorated, so a typo fails at
import time rather than on the first request in production.

## Share limits between processes

An in-memory limiter only sees its own process. To share limits between
workers and hosts, store them in Redis (6.2 or newer) or Valkey:

```python
from throttlr import Limiter
from throttlr.backends import RedisBackend

backend = RedisBackend.from_url("redis://localhost:6379/0")
limiter = Limiter(backend)  # the same API as above

...
await backend.aclose()  # on shutdown
```

Each call is one round trip to Redis. See [Backends](guide/backends.md) for
connection pools and the guarantees Redis gives.

## Next steps

- Serving HTTP? [FastAPI and Starlette](guide/fastapi.md).
- Limiting LLM tokens? [Reservations](guide/reservations.md).
- Rolling out a new limit? [Shadow mode](guide/shadow-mode.md).
- Going to production? Decide what happens [when Redis fails](guide/failures.md),
  and [export metrics](guide/metrics.md).
