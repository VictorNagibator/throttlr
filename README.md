# throttlr

[![CI](https://github.com/VictorNagibator/throttlr/actions/workflows/ci.yml/badge.svg)](https://github.com/VictorNagibator/throttlr/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12%20%7C%203.13%20%7C%203.14-blue)](https://www.python.org/)
[![Typed](https://img.shields.io/badge/typing-mypy%20strict-informational)](https://mypy.readthedocs.io/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

**Async-first, distributed rate limiting for Python services and LLM-era APIs.**

> **Status: pre-alpha.** The core value types are in place and the API below
> is the *target design*: it is being implemented milestone by milestone (see
> [Roadmap](#roadmap)). Feedback on the design is very welcome.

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
| **Time makes tests slow and flaky.** | **Injectable clock** and a shipped **pytest plugin**, so you can test your limits in microseconds with exact assertions. |
| **Limits are invisible.** | First-class **hooks for metrics/tracing** (Prometheus, OpenTelemetry). |

Also: **zero required dependencies**, `mypy --strict` clean with `py.typed`,
server-side time in Redis (immune to clock skew between hosts), standard
`RateLimit-*` / `Retry-After` headers, and five algorithms behind one interface:
fixed window, sliding window counter, sliding log, token bucket and **GCRA**.

## Target API

```python
from throttlr import Limiter, Rate
from throttlr.backends import RedisBackend

limiter = Limiter(
    backend=RedisBackend.from_url("redis://localhost:6379"),
    on_backend_error="allow",  # fail-open: availability over strictness
)

# Compound limit, checked atomically: either both rates are charged or neither.
result = await limiter.hit("user:42", Rate.parse_many("10/second; 1000/day"))
if not result.allowed:
    print(f"slow down, retry in {result.retry_after:.1f}s")

# Reservations: limit an LLM endpoint by tokens without knowing the count upfront.
tokens = Rate.parse("200000/minute")
async with limiter.reserve("team:7", tokens, cost=4_000) as reservation:
    response = await llm.complete(prompt)
    await reservation.commit(response.usage.total_tokens)  # refund or top up the difference

# Shadow mode: see what *would* be blocked before enforcing anything.
shadow = Limiter(backend=..., shadow=True)
```

FastAPI integration:

```python
from fastapi import Depends, FastAPI
from throttlr.integrations.fastapi import RateLimit, by_ip

app = FastAPI()


@app.get("/search", dependencies=[Depends(RateLimit(limiter, "30/minute", key=by_ip))])
async def search(q: str) -> list[str]: ...
```

Testing your own code:

```python
from throttlr import ManualClock


async def test_login_is_throttled(limiter_factory):
    clock = ManualClock()
    limiter = limiter_factory(clock=clock)
    ...
    clock.advance(60)  # no sleep(): the test runs instantly
```

## What works today

```python
>>> from throttlr import Rate
>>> Rate.parse("100 per 5 minutes")
Rate(limit=100, period=300.0)
>>> [str(r) for r in Rate.parse_many("10/s; 50000/day")]
['10/s', '50000/d']
>>> Rate.parse("10/s").emission_interval
0.1
```

## Roadmap

- [x] **0. Foundation**: project layout, CI, strict typing, `Rate`, `Clock`, result model
- [ ] **1. MVP**: `Limiter`, in-memory backend, fixed window + token bucket
- [ ] **2. Redis**: Lua-based backend, server-side time, concurrency tests
- [ ] **3. FastAPI**: dependency + middleware, `RateLimit-*` headers → **v0.1.0 on PyPI**
- [ ] **4. Production features**: GCRA, sliding windows, atomic compound limits, reservations, shadow mode, failure policy
- [ ] **5. Quality**: property-based invariants, benchmarks vs. other libraries, docs site
- [ ] **6. Extras**: metrics hooks, local deny-cache, Redis Cluster support

Design decisions are documented in [docs/design.md](docs/design.md).

## Development

Requires [uv](https://docs.astral.sh/uv/).

```bash
uv sync                      # create .venv and install all dev dependencies
uv run pre-commit install    # lint + format on every commit
uv run pytest --cov          # tests with coverage (threshold: 90%)
uv run mypy                  # strict type checking
uv run ruff check . && uv run ruff format --check .
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for conventions (Conventional Commits, docstrings, tests).

## License

[MIT](LICENSE)
