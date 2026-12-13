# throttlr

**Async-first, distributed rate limiting for Python services and LLM-era APIs.**

!!! warning "Pre-alpha"
    throttlr is not on PyPI yet and its API may still change. Everything
    documented here is implemented and tested; v0.1.0 follows once the
    [roadmap](https://github.com/VictorNagibator/throttlr#roadmap) is complete.

Python already has solid rate limiters: several algorithms, Redis storage,
FastAPI integration. throttlr does all of that too, and treats it as the
baseline. It focuses on the problems you meet **in production**:

| Problem | What throttlr does |
|---|---|
| **Compound limits leak.** "10/second *and* 1000/day" checked one by one means a request rejected by the daily limit has already spent a per-second token, and parallel requests race between the checks. | [Atomic compound limits](guide/rates.md#compound-limits): all rates are checked and charged all-or-nothing, in one round trip. |
| **Cost is unknown upfront.** An LLM call should be limited by tokens, but you only know the count after the response. | [Reservations](guide/reservations.md): reserve an estimate, then `commit(actual)`. The difference is refunded or charged, atomically. |
| **New limits are scary to roll out.** Too strict, and you cut off real users. | [Shadow mode](guide/shadow-mode.md): evaluate and report every decision without enforcing it. |
| **Redis goes down.** Should every request fail? | An explicit [failure policy](guide/failures.md) (fail open or fail closed) with a circuit breaker, plus a [deny-cache](guide/deny-cache.md) so already-blocked clients do not reach Redis at all. |
| **Limits are invisible.** | [Hooks](guide/metrics.md) report every decision, with ready-made Prometheus and OpenTelemetry metrics. |
| **Time makes tests slow and flaky.** | An [injectable clock](guide/testing.md): test your limits in microseconds, with exact assertions. |

Also: zero required dependencies, `mypy --strict` clean with `py.typed`,
server-side time in Redis (immune to clock skew between hosts), standard
`RateLimit` and `Retry-After` headers, and five algorithms behind one
interface.

## A taste

```python
import asyncio
from throttlr import Limiter

limiter = Limiter()  # in memory; pass a RedisBackend to share limits between hosts


async def main() -> None:
    # Both rates are checked and charged together, or not at all.
    result = await limiter.hit("user:42", "10/second; 1000/day")
    print(result.allowed, result.remaining)  # True 9


asyncio.run(main())
```

In a FastAPI app:

```python
from fastapi import Depends, FastAPI
from throttlr import Limiter
from throttlr.integrations.fastapi import RateLimit

app = FastAPI()
limiter = Limiter()


@app.get("/search", dependencies=[Depends(RateLimit(limiter, "30/minute"))])
async def search(q: str) -> list[str]: ...
```

## Where to go next

- [Getting started](getting-started.md): install, first limits, Redis.
- The **Guide** explains each feature: when to use it and what it guarantees.
- The [API reference](reference/index.md) documents every public class and function.
- [Design notes](design.md) record *why* things are built the way they are.
- [Benchmarks](benchmarks.md) compare throttlr with `limits`.
