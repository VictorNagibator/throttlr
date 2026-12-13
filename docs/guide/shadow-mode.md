# Shadow mode

A new limit on live traffic is a guess about how many legitimate users it will
block. Shadow mode turns the guess into a measurement: the limiter runs the
full algorithm and stores state as usual, but blocks nothing.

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

## What a shadow limiter does

- Results keep the **real verdict** in `allowed` and are marked `shadow=True`.
- `enforce()`, `@limiter.limit`, `async with limiter.reserve(...)`, the FastAPI
  dependency and the middleware let every request through.
- The HTTP integrations send neither `429` nor quota headers. Headers would
  make well-behaved clients slow down and skew the measurement.
- Every would-be denial is logged at `WARNING` to the `throttlr.shadow` logger,
  with the key, the binding rate and `retry_after`. To count them instead,
  use the [metrics hooks](metrics.md): would-be denials have
  `outcome="denied"` and `shadow="true"`.

!!! warning "`hit()` callers must check `shadow` too"
    `hit()` never blocks anything by itself: it returns a result. Code that
    blocks on `result.allowed` must also check `result.shadow`, or it will
    enforce the limit anyway.

## Counters behave as if the limit were enforced

A would-be denial charges nothing, exactly like a real denial. Counters
therefore evolve as they would under enforcement, so the log shows what
enforcement would do, not a pessimistic approximation. Turning `shadow` off
later continues from the same state.

## Rolling out one limit next to enforced ones

Give the new limit its own shadow limiter on the same backend:

```python
from fastapi import Depends, FastAPI
from throttlr import Limiter
from throttlr.backends import RedisBackend
from throttlr.integrations.fastapi import RateLimit

app = FastAPI()
backend = RedisBackend.from_url("redis://localhost:6379/0")
limiter = Limiter(backend)
shadow = Limiter(backend, shadow=True, prefix="shadow")


@app.post(
    "/v1/generate",
    dependencies=[
        Depends(RateLimit(limiter, "60/minute")),  # enforced
        Depends(RateLimit(shadow, "20/minute")),  # measured
    ],
)
async def generate() -> dict[str, str]: ...
```

A shadow limiter stores state under the same keys as an enforcing one. If both
check the same key with the same rate, give the shadow limiter its own
`prefix`, as above, so they do not share a counter.

Once the log shows the limit only catches the traffic you meant to catch,
move the rate to the enforcing limiter.
