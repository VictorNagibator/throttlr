# throttlr

[![PyPI](https://img.shields.io/pypi/v/throttlr)](https://pypi.org/project/throttlr/)
[![CI](https://github.com/VictorNagibator/throttlr/actions/workflows/ci.yml/badge.svg)](https://github.com/VictorNagibator/throttlr/actions/workflows/ci.yml)
[![Docs](https://img.shields.io/badge/docs-victornagibator.github.io%2Fthrottlr-blue)](https://victornagibator.github.io/throttlr/)
[![Python](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12%20%7C%203.13%20%7C%203.14-blue)](https://www.python.org/)
[![Typed](https://img.shields.io/badge/typing-mypy%20strict-informational)](https://mypy.readthedocs.io/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

**Async-first, distributed rate limiting for Python services and LLM-era APIs.**

**Documentation: [victornagibator.github.io/throttlr](https://victornagibator.github.io/throttlr/)**

> **Status: alpha.** Everything documented here is implemented and tested,
> but the API may still change before 1.0. Feedback is very welcome: please
> [open an issue](https://github.com/VictorNagibator/throttlr/issues).

---

## Why another rate limiter?

Python already has solid rate limiters: they ship several algorithms, Redis
storage and FastAPI integration. throttlr does too, and treats all of that as
the baseline. It focuses on the problems you only meet **in production**:

| Problem | What throttlr does |
|---|---|
| **Compound limits leak.** "10/second *and* 1000/day" checked one by one means a request rejected by the daily limit has already spent a per-second token, and parallel requests race between the checks. | **Atomic compound limits**: all rates are checked and consumed **all-or-nothing in a single round-trip** (one Lua script in Redis). |
| **Cost is unknown upfront.** An LLM call should be limited by *tokens*, but you only know the real count after the response. | **Reservations**: reserve an estimate, then `commit(actual)`. The difference is refunded or charged, atomically. |
| **New limits are scary to roll out.** Too strict, and you cut off real users. | **Shadow mode**: evaluate and report every decision without enforcing it. Measure first, then flip the switch. |
| **Redis goes down.** Should every request fail? | **Explicit failure policy** (fail-open / fail-closed) with a circuit breaker, plus a **local deny-cache** so already-blocked clients don't hit Redis at all during an attack. |
| **Time makes tests slow and flaky.** | **Injectable clock**: `ManualClock` moves only when a test says so, so you can test your limits in microseconds with exact assertions. |
| **Limits are invisible.** | **Hooks** report every decision, with ready-made **Prometheus and OpenTelemetry** metrics. |

Also: **zero required dependencies**, `mypy --strict` clean with `py.typed`,
server-side time in Redis (immune to clock skew between hosts), standard
`RateLimit-*` / `Retry-After` headers, and five algorithms behind one interface:
fixed window, sliding window counter, sliding log, token bucket and **GCRA**.

## Installation

```bash
pip install throttlr                  # in-process limits, no dependencies
pip install "throttlr[redis]"         # limits shared through Redis, Valkey or Redis Cluster
pip install "throttlr[fastapi]"       # FastAPI dependency and ASGI middleware
pip install "throttlr[flask]"         # or "throttlr[django]": sync views and middleware
pip install "throttlr[prometheus]"    # or "throttlr[opentelemetry]": metrics
```

Python 3.10 or newer.

## Quick start

In-process limiting with atomic compound limits, five algorithms and a decorator:

```python
import asyncio
from throttlr import FixedWindow, Limiter, RateLimitExceeded

limiter = Limiter()  # in-memory backend, token bucket algorithm


async def main() -> None:
    # Compound limit, all-or-nothing: a request denied by "1000/day"
    # does not consume "10/second" capacity.
    result = await limiter.hit("user:42", "10/second; 1000/day")
    print(result.allowed, result.remaining)  # True 9

    # Weighted cost, e.g. LLM tokens.
    await limiter.hit("team:7", "200000/minute", cost=4_000)

    # Raise instead of returning a result.
    try:
        await limiter.enforce("user:42", "1/minute")
        await limiter.enforce("user:42", "1/minute")
    except RateLimitExceeded as exc:
        print(f"retry in {exc.result.retry_after:.0f}s")


@limiter.limit("5/minute", key=lambda email: f"login:{email}")
async def send_login_code(email: str) -> None: ...


asyncio.run(main())
```

Share limits between processes and hosts with Redis (`pip install "throttlr[redis]"`):

```python
from throttlr import Limiter
from throttlr.backends import RedisBackend

backend = RedisBackend.from_url("redis://localhost:6379/0")
limiter = Limiter(backend)  # same API as above
```

Every call is exactly one round-trip: a Lua script evaluates all rates of a
compound limit and commits them all-or-nothing inside Redis, using the server's
clock so that clock skew between hosts cannot inflate anyone's quota. Tested
against Redis 6.2, 7, 8, Valkey 8 and a three-node Redis Cluster
(`RedisBackend.from_url(url, cluster=True)`): the key is a hash tag, so all
rates of a compound limit share a slot and stay atomic.

### Reservations: limit by a cost you only know afterwards

An LLM call should count against a tokens-per-minute budget, but the token
count is only in the response. Charging afterwards lets concurrent requests
overshoot the budget; charging the estimate is never accurate. Reserve the
estimate, then commit the real cost:

```python
import asyncio
from throttlr import Limiter

limiter = Limiter()


async def call_llm(prompt: str) -> int:
    return 1_200  # stand-in: tokens the model actually used


async def main() -> None:
    async with limiter.reserve("team:7", "200000/minute", cost=4_000) as reservation:
        # Concurrent requests already see the 4000 tokens as taken.
        used = await call_llm("Summarise this document")
        quota = await reservation.commit(used)  # refunds the 2800 unused tokens
    print(quota.remaining)  # 198800


asyncio.run(main())
```

The correction is atomic across all rates of a compound limit. Using more
than estimated is charged on top and never refused (the work is done), so
the client simply waits longer next time. A reservation that is never
committed, because the handler crashed, keeps its estimate; `cancel()`
refunds it when nothing was consumed. `async with` raises
`RateLimitExceeded` on denial, while `await limiter.reserve(...)` returns a
reservation to inspect.

Refunds go back where the cost was charged: windowed algorithms and the
sliding log never let a late refund inflate a later window. Property tests
replay reservations with late, out-of-order commits to check this.

### Shadow mode: measure a limit before enforcing it

A new limit on live traffic is a guess about how many legitimate users it
will block. Run it in shadow mode first:

```python
import asyncio
import logging
from throttlr import Limiter

logging.basicConfig(level=logging.WARNING)
limiter = Limiter(shadow=True)


async def main() -> None:
    for _ in range(3):
        result = await limiter.enforce("user:42", "2/minute")  # never raises
    print(result.allowed, result.shadow)  # False True


asyncio.run(main())
# WARNING:throttlr.shadow:shadow mode: would deny key='user:42' rate=2/m retry_after=30.000s
```

The limiter runs the full algorithm and stores state as usual, but nothing is
blocked: `enforce()`, `@limiter.limit`, `async with limiter.reserve(...)`, the
FastAPI dependency and the middleware let every request through, and the HTTP
integrations send neither `429` nor quota headers (which would make clients
slow down and skew the measurement). Results keep the real verdict in
`allowed` and are marked `shadow=True`; every would-be denial is logged to
the `throttlr.shadow` logger.

A would-be denial charges nothing, exactly like a real one, so the counters
evolve as if the limit were enforced, and flipping `shadow` off continues from
the same state. To roll out one new limit next to enforced ones, give it its
own shadow limiter on the same backend:

```python
shadow = Limiter(backend, shadow=True)


@app.post("/v1/generate", dependencies=[Depends(RateLimit(shadow, "20/minute"))])
async def generate() -> dict[str, str]: ...
```

### When Redis goes down: failure policy and circuit breaker

There is no right default for an outage: a login endpoint should refuse
requests it cannot count, a public catalogue should serve them. So the choice
is explicit, per limiter:

```python
from throttlr import CircuitBreaker, Limiter
from throttlr.backends import RedisBackend

backend = RedisBackend.from_url("redis://localhost:6379")
breaker = CircuitBreaker(failure_threshold=5, recovery_timeout=10.0)

catalogue = Limiter(backend, on_backend_error="allow", breaker=breaker)  # fail open
login = Limiter(backend, on_backend_error="deny", breaker=breaker)  # fail closed
```

`"raise"` (the default) propagates `BackendError`. With `"allow"` or `"deny"`
the request is admitted or refused, the result has `degraded=True` (its quota
is unknown, so `remaining` is `0` and the HTTP integrations send no quota
headers), and each absorbed failure is logged to the `throttlr.failure`
logger. A degraded denial behaves like any other: `enforce()` raises
`RateLimitExceeded`, the integrations answer `429` with `Retry-After`.

After `failure_threshold` consecutive failures the breaker opens: calls fail
at once with `CircuitOpenError` instead of waiting for a dead server's
timeouts. After `recovery_timeout` seconds one request probes the backend and
closes the circuit if it answers. Every limiter has a breaker; pass the same
one to limiters that share a backend, as above, so they react to an outage
together. A reservation admitted while the backend was down charged nothing,
so its `commit()` does nothing; a failing `commit()` always raises, since the
policy decides admissions, and the reservation can be committed again.

### Metrics: Prometheus, OpenTelemetry or your own hook

Every limiter reports each decision to its hooks, plain callables that receive
a `LimitEvent`. Ready-made hooks export metrics
(`pip install "throttlr[prometheus]"` or `"throttlr[opentelemetry]"`):

```python
from throttlr.integrations.prometheus import PrometheusMetrics

metrics = PrometheusMetrics()
api = Limiter(backend, hooks=[metrics.hook("api")])
login = Limiter(backend, hooks=[metrics.hook("login")])
```

`throttlr_decisions_total` counts decisions by limiter, operation, rates and
outcome (`allowed`, `denied`, `error`), with `shadow` and `degraded` labels, so
one query shows what a shadow limit would deny or how often Redis was down;
`throttlr_backend_duration_seconds` times the backend. The client key is
never a label. A hook that raises is logged and skipped: observing a limit
never breaks it.

### Deny-cache: blocked clients cost no round trip

A client that keeps sending after it is blocked costs a Redis round trip per
request. A denial already says when the client may come back, so a
`DenyCache` remembers it in the process and answers locally until then:

```python
from throttlr import DenyCache

limiter = Limiter(backend, deny_cache=DenyCache(max_size=10_000))
```

It only repeats denials the backend gave, per rate, for requests of the same
cost or more, and only until `retry_after`. Property tests check that no
algorithm would admit such a request earlier, and that a limiter with a cache
makes exactly the same decisions as one without. Refunds through the same
limiter clear the affected entries. Known-blocked clients also stay blocked
during a Redis outage, even when failing open.

### FastAPI and Starlette

`pip install "throttlr[fastapi]"`. Per-route limits are dependencies; a global
limit is a pure ASGI middleware (safe for streaming responses):

```python
from fastapi import Depends, FastAPI
from throttlr import Limiter, RateLimitResult
from throttlr.integrations.fastapi import RateLimit, by_header
from throttlr.integrations.starlette import RateLimitMiddleware

app = FastAPI()
limiter = Limiter()

# Global safety net for every route, except health checks.
app.add_middleware(
    RateLimitMiddleware,
    limiter=limiter,
    rates="300/minute",
    exempt=lambda request: request.url.path == "/health",
)


# Per route, per client IP (the default key).
@app.get("/search", dependencies=[Depends(RateLimit(limiter, "30/minute"))])
async def search(q: str) -> list[str]: ...


# Compound limit per API key; the endpoint receives the decision.
@app.post("/v1/generate")
async def generate(
    quota: RateLimitResult = Depends(
        RateLimit(limiter, "10/minute; 1000/day", key=by_header("X-API-Key"))
    ),
) -> dict[str, int]:
    return {"remaining": quota.remaining}
```

Responses carry the IETF draft headers, naming every policy and the binding one;
denied requests get `429` with `Retry-After`:

```http
HTTP/1.1 429 Too Many Requests
RateLimit-Policy: "10/m";q=10;w=60, "1000/d";q=1000;w=86400
RateLimit: "10/m";r=0;t=42
Retry-After: 42
```

Details that matter in production: API keys are hashed before they become
storage keys, `by_ip` documents why `X-Forwarded-For` is not trusted, per-route
counters use the path *template* (`/users/{id}`), and the key and cost can be
computed from the request, e.g. to charge by requested LLM tokens. Legacy
`X-RateLimit-*` headers are one option away. A complete runnable service is in
[examples/fastapi_app.py](examples/fastapi_app.py).

### Synchronous code: Flask, Django, scripts

`SyncLimiter` wraps a limiter with blocking methods (`hit`, `enforce`, `peek`,
`reset`, `reserve` and a decorator) for code without an event loop. With the
memory backend it runs in the calling thread; with Redis, on one background
event loop shared by all threads.

```python
from flask import Flask
from throttlr import Limiter, SyncLimiter
from throttlr.backends import RedisBackend
from throttlr.integrations.flask import RateLimit, RateLimitExtension

limiter = SyncLimiter(Limiter(RedisBackend.from_url("redis://localhost:6379/0")))
app = Flask(__name__)
RateLimitExtension(app, limiter=limiter, rates="300/minute")  # every request


@app.post("/v1/generate")
@RateLimit(limiter, "10/minute; 500/day")  # one view
def generate() -> str: ...
```

Django gets the same pair: a `@rate_limit(...)` view decorator and a
`RateLimitMiddleware` configured through `settings.THROTTLR`. See
[Flask and Django](https://victornagibator.github.io/throttlr/guide/flask-django/).

### Testing your limits

Nothing reads the clock behind your back: give the memory backend a
`ManualClock` and move time yourself, without `sleep()`:

```python
from throttlr import Limiter, ManualClock
from throttlr.backends import MemoryBackend


async def test_login_is_throttled() -> None:
    clock = ManualClock()
    limiter = Limiter(MemoryBackend(clock=clock))
    for _ in range(5):
        await limiter.enforce("login:ann@example.com", "5/minute")

    denied = await limiter.hit("login:ann@example.com", "5/minute")
    assert denied.retry_after == 12.0  # decisions are exact

    clock.advance(12)  # the test runs in microseconds
    assert (await limiter.hit("login:ann@example.com", "5/minute")).allowed
```

### Choosing an algorithm

Pick one with `Limiter(algorithm=GCRA())`. All five work with every backend
and every feature (compound limits, weighted cost, HTTP headers).

| Algorithm | State per key | Behaviour | Good for |
|---|---|---|---|
| `TokenBucket` (default) | 2 numbers | Bursts up to the limit, then a steady rate | General API limits |
| `GCRA` | 1 number | Identical decisions to the token bucket | The same, with the smallest footprint in Redis |
| `SlidingWindow` | 3 numbers | Weighted estimate of the last period; no boundary burst | Per-period quotas ("1000/hour") at high volume |
| `SlidingLog` | up to `limit` entries | Exact: no interval of one period exceeds the limit | Small, strict limits: logins, password resets |
| `FixedWindow` | 2 numbers | Counter reset at window boundaries; allows 2x bursts at the edge | Cheapest option when edge bursts are acceptable |

Every algorithm is covered by property-based tests that check its guarantee
for thousands of random request patterns: upper bounds on admitted traffic,
an honest `retry_after` (waiting exactly that long is enough), and GCRA's
equivalence to the token bucket. The Redis scripts are checked against the
Python reference implementation on random traffic (a *parity* test), so the
two can never silently diverge.

## Roadmap

- [x] **0. Foundation**: project layout, CI, strict typing, `Rate`, `Clock`, result model
- [x] **1. MVP**: `Limiter` with atomic compound limits, in-memory backend, fixed window + token bucket, decorator
- [x] **2. Redis**: Lua-based backend, server-side time, concurrency and parity tests
- [x] **3. FastAPI**: dependency + ASGI middleware, IETF `RateLimit` headers
- [x] **4. Production features**
  - [x] GCRA, sliding window counter, sliding log
  - [x] reservations for unknown cost
  - [x] shadow mode
  - [x] failure policy with a circuit breaker
- [x] **5. Quality**
  - [x] benchmarks vs. other libraries
  - [x] [docs site](https://victornagibator.github.io/throttlr/)
- [x] **6. Extras**
  - [x] metrics hooks (Prometheus, OpenTelemetry)
  - [x] local deny-cache
  - [x] Redis Cluster support
- [x] **v0.1.0 on PyPI**
- [x] **0.1.2**: `peek` and `reset`, a synchronous API, Flask and Django integrations

Design decisions are documented in [docs/design.md](docs/design.md).
Benchmarks against `limits` are in [docs/benchmarks.md](docs/benchmarks.md).

## Development

Requires [uv](https://docs.astral.sh/uv/).

```bash
uv sync                      # create .venv and install all dev dependencies
uv run pre-commit install    # lint + format on every commit
uv run pytest --cov          # tests with coverage (threshold: 90%); Redis tests need Docker
uv run mypy                  # strict type checking
uv run ruff check . && uv run ruff format --check .
uv run zensical serve        # docs site with live reload at http://127.0.0.1:8000
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for conventions (Conventional Commits, docstrings, tests).

## License

[MIT](LICENSE)
