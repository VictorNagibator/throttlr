# Reservations

Some costs are only known after the work is done. An LLM call should count
against a tokens-per-minute budget, but the token count is in the response.
Charging afterwards lets concurrent requests overshoot the budget, since none
of them sees the others' cost yet. Charging an estimate is never accurate.

A reservation does both: it charges the estimate up front, so concurrent
requests see it at once, and corrects it when the real cost is known.

```python
import asyncio
from throttlr import Limiter

limiter = Limiter()


async def call_llm(prompt: str) -> int:
    return 1_200  # stand-in: the tokens the model actually used


async def main() -> None:
    async with limiter.reserve("team:7", "200000/minute", cost=4_000) as reservation:
        # Concurrent requests already see the 4000 tokens as taken.
        used = await call_llm("Summarise this document")
        quota = await reservation.commit(used)  # refunds the 2800 unused tokens
    print(quota.remaining)  # 198800


asyncio.run(main())
```

## How the correction works

[`commit(actual)`][throttlr.Reservation.commit] applies `actual - estimate`
to every rate of the reservation, atomically:

- **Less than estimated:** the difference is refunded. A refund never raises
  the quota above full. Windowed algorithms (fixed window, sliding window,
  sliding log) only refund into the window the estimate was charged to: if
  that window is over, the refund is dropped, because giving it to a later
  window would let that window overshoot.
- **More than estimated:** the extra is charged and never refused, since the
  work is already done. The quota may go into debt, and the client waits
  longer for its next request.

[`cancel()`][throttlr.Reservation.cancel] refunds the whole estimate, for
work that consumed nothing (for example, a request that failed before reaching
the model). A reservation can be committed or cancelled once; `settled` tells
whether it already was. A second `commit()` or `cancel()` started while the
first is still waiting for the backend raises `RuntimeError` instead of
applying the correction twice.

!!! warning "Retrying a failed commit"
    A `commit()` that raises `BackendError` leaves the reservation open. The
    error does not always mean that nothing happened: after a timeout, Redis
    may have applied the correction and only the reply was lost. A second
    `commit()` then applies it twice, so a refund returns too much. The same
    goes for a commit that was cancelled. If exceeding the budget is worse than
    losing a refund, do not retry when `actual` is below the estimate: the
    estimate stays charged. If the actual cost is above it, a retry can only
    overcharge.

A reservation that is never committed, because the handler crashed, keeps its
estimate. That errs on the side of the budget.

## `async with` or `await`

`async with limiter.reserve(...)` raises
[`RateLimitExceeded`][throttlr.RateLimitExceeded] if the estimate is denied,
like [`enforce()`][throttlr.Limiter.enforce].

`await limiter.reserve(...)` returns the [`Reservation`][throttlr.Reservation]
whatever the decision; check `reservation.allowed` yourself. A denied
reservation charged nothing and has nothing to commit.

```python
reservation = await limiter.reserve("team:7", "200000/minute", cost=4_000)
if not reservation.allowed:
    retry_in = reservation.result.retry_after
    ...
```

## Choosing the estimate

The estimate is what concurrent requests see, so it decides how close to the
budget you can get without overshooting:

- **The maximum** (for an LLM, the prompt tokens plus `max_tokens`) never
  overshoots; the refund returns the rest. Concurrency is lower while calls
  are in flight.
- **A typical value** admits more concurrent calls, at the price of some debt
  when a call costs more than expected.

The estimate must be between 1 and the smallest limit of the reservation, like
any `cost`.

## In combination with other features

- In [shadow mode](shadow-mode.md), `async with` never raises, and committing a
  reservation that would have been denied does nothing.
- When the backend is down and the [failure policy](failures.md) admits the
  request, nothing was charged, so `commit()` does nothing. A `commit()` that
  fails because of the backend always raises, since the policy only decides
  admissions; the reservation stays open (see the warning above on retrying).
