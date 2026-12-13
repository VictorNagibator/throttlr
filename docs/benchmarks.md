# Benchmarks

throttlr compared with [`limits`](https://github.com/alisaifee/limits), the
library behind slowapi, on the same machine, the same Redis and the same
client library (redis-py). The script is
[`benchmarks/bench.py`](../benchmarks/bench.py); the
[Benchmarks workflow](../.github/workflows/benchmarks.yml) runs it on a GitHub
runner against Redis 8.

Numbers below: Python 3.13.18 on Linux x86_64, 4 CPUs; throttlr 0.0.1, limits 5.8.0, redis 8.2.0. Shared runners are noisy: treat differences under ~10% as
noise, and run the script on your own hardware before drawing conclusions.

## Summary

* **Compound limits are where the libraries differ in behaviour.** throttlr
  charges every rate or none. Checking rates one by one, as code built on
  `limits` does, charges the rates checked before the one that denies: with
  `50/hour; 10/minute`, a burst that got 10 requests through leaves *no* hourly
  quota, and the client is locked out for an hour.
* **On Redis, `limits` is about 1.4 to 1.5 times faster for a single rate.**
  Both send one script per decision, but throttlr's scripts do more on the
  server: they read Redis time (`TIME`) instead of trusting the client clock,
  keep state in a hash, and compute `retry_after` and the reset time for every
  rate. With a compound limit the gap narrows to 1.1 to 1.25 times, since
  throttlr still makes one round trip and `limits` makes one per rate; over a
  real network, where a round trip costs far more than on localhost, that
  should favour throttlr (not measured here).
* **In memory both are in the microseconds.** `limits` FixedWindow takes about
  2 µs per decision, throttlr 4 to 6 µs, which is negligible next to any request
  handler. `SlidingLog` is the slowest throttlr algorithm by design: it keeps
  one entry per admitted unit to be exact.

The *Admitted* column checks that both libraries made comparable decisions:
traffic is spread over 200 keys at `50/minute` each, so most requests are
denied and both paths are measured.

## Compound limits

A burst of 100 requests from one client against `10/minute` and `50/hour`, both with a fixed window. 10 are admitted, so 40 of the hourly quota should be left.

| Library | Rates, in the order checked | Admitted | Hourly quota left |
|---|---|---:|---:|
| throttlr | `10/minute; 50/hour` | 10 | 40 |
| limits | `10/minute; 50/hour` | 10 | 40 |
| throttlr | `50/hour; 10/minute` | 10 | 40 |
| limits | `50/hour; 10/minute` | 10 | 0 |

## Speed

#### memory, `50/minute`, 1 coroutine

| Contender | Decisions/s | p50 | p99 | Admitted |
|---|---:|---:|---:|---:|
| throttlr TokenBucket | 223,710 | 4 µs | 6 µs | 40% |
| throttlr GCRA | 221,076 | 4 µs | 9 µs | 40% |
| throttlr FixedWindow | 228,754 | 4 µs | 5 µs | 40% |
| throttlr SlidingWindow | 214,698 | 4 µs | 5 µs | 40% |
| throttlr SlidingLog | 106,174 | 10 µs | 14 µs | 40% |
| limits FixedWindow | 527,411 | 2 µs | 2 µs | 40% |
| limits SlidingWindowCounter | 349,924 | 2 µs | 4 µs | 40% |
| limits MovingWindow | 361,532 | 2 µs | 28 µs | 40% |

#### memory, `50/minute`, 64 coroutines

| Contender | Decisions/s | p50 | p99 | Admitted |
|---|---:|---:|---:|---:|
| throttlr TokenBucket | 222,214 | 4 µs | 8 µs | 40% |
| throttlr GCRA | 224,644 | 4 µs | 5 µs | 40% |
| throttlr FixedWindow | 222,279 | 4 µs | 9 µs | 40% |
| throttlr SlidingWindow | 203,969 | 5 µs | 6 µs | 40% |
| throttlr SlidingLog | 106,109 | 10 µs | 14 µs | 40% |
| limits FixedWindow | 545,634 | 2 µs | 2 µs | 40% |
| limits SlidingWindowCounter | 365,829 | 2 µs | 3 µs | 40% |
| limits MovingWindow | 494,882 | 2 µs | 4 µs | 40% |

#### memory, `50/minute; 1000/hour`, 1 coroutine

| Contender | Decisions/s | p50 | p99 | Admitted |
|---|---:|---:|---:|---:|
| throttlr TokenBucket | 145,505 | 6 µs | 11 µs | 40% |
| throttlr GCRA | 145,201 | 6 µs | 11 µs | 40% |
| throttlr FixedWindow | 148,841 | 6 µs | 7 µs | 40% |
| throttlr SlidingWindow | 137,772 | 7 µs | 10 µs | 40% |
| throttlr SlidingLog | 59,033 | 18 µs | 28 µs | 40% |
| limits FixedWindow | 405,963 | 2 µs | 3 µs | 40% |
| limits SlidingWindowCounter | 254,015 | 2 µs | 7 µs | 40% |
| limits MovingWindow | 224,722 | 2 µs | 87 µs | 40% |

#### memory, `50/minute; 1000/hour`, 64 coroutines

| Contender | Decisions/s | p50 | p99 | Admitted |
|---|---:|---:|---:|---:|
| throttlr TokenBucket | 146,234 | 6 µs | 11 µs | 40% |
| throttlr GCRA | 147,155 | 6 µs | 11 µs | 40% |
| throttlr FixedWindow | 147,725 | 6 µs | 7 µs | 40% |
| throttlr SlidingWindow | 138,700 | 7 µs | 11 µs | 40% |
| throttlr SlidingLog | 59,063 | 18 µs | 24 µs | 40% |
| limits FixedWindow | 408,662 | 2 µs | 3 µs | 40% |
| limits SlidingWindowCounter | 248,642 | 2 µs | 9 µs | 40% |
| limits MovingWindow | 358,954 | 2 µs | 9 µs | 40% |

#### Redis, `50/minute`, 1 coroutine

| Contender | Decisions/s | p50 | p99 | Admitted |
|---|---:|---:|---:|---:|
| throttlr TokenBucket | 8,439 | 113 µs | 178 µs | 42% |
| throttlr GCRA | 8,613 | 111 µs | 161 µs | 42% |
| throttlr FixedWindow | 8,531 | 111 µs | 178 µs | 40% |
| throttlr SlidingWindow | 8,503 | 114 µs | 173 µs | 40% |
| throttlr SlidingLog | 6,182 | 154 µs | 274 µs | 40% |
| limits FixedWindow | 11,813 | 82 µs | 111 µs | 40% |
| limits SlidingWindowCounter | 11,144 | 88 µs | 127 µs | 40% |
| limits MovingWindow | 11,001 | 88 µs | 130 µs | 40% |

#### Redis, `50/minute`, 64 coroutines

| Contender | Decisions/s | p50 | p99 | Admitted |
|---|---:|---:|---:|---:|
| throttlr TokenBucket | 15,231 | 4,246 µs | 4,872 µs | 41% |
| throttlr GCRA | 15,204 | 4,308 µs | 4,671 µs | 41% |
| throttlr FixedWindow | 15,344 | 4,291 µs | 4,733 µs | 40% |
| throttlr SlidingWindow | 15,086 | 4,326 µs | 4,884 µs | 40% |
| throttlr SlidingLog | 13,537 | 4,414 µs | 8,766 µs | 40% |
| limits FixedWindow | 22,525 | 2,816 µs | 3,371 µs | 40% |
| limits SlidingWindowCounter | 21,695 | 2,926 µs | 3,251 µs | 40% |
| limits MovingWindow | 21,018 | 3,045 µs | 3,222 µs | 40% |

#### Redis, `50/minute; 1000/hour`, 1 coroutine

| Contender | Decisions/s | p50 | p99 | Admitted |
|---|---:|---:|---:|---:|
| throttlr TokenBucket | 7,323 | 131 µs | 201 µs | 42% |
| throttlr GCRA | 7,215 | 135 µs | 195 µs | 42% |
| throttlr FixedWindow | 7,159 | 134 µs | 199 µs | 40% |
| throttlr SlidingWindow | 7,083 | 137 µs | 207 µs | 40% |
| throttlr SlidingLog | 4,061 | 245 µs | 355 µs | 40% |
| limits FixedWindow | 8,323 | 90 µs | 212 µs | 40% |
| limits SlidingWindowCounter | 7,850 | 95 µs | 215 µs | 40% |
| limits MovingWindow | 7,701 | 95 µs | 231 µs | 40% |

#### Redis, `50/minute; 1000/hour`, 64 coroutines

| Contender | Decisions/s | p50 | p99 | Admitted |
|---|---:|---:|---:|---:|
| throttlr TokenBucket | 12,723 | 4,956 µs | 5,889 µs | 41% |
| throttlr GCRA | 12,947 | 4,961 µs | 5,654 µs | 41% |
| throttlr FixedWindow | 12,869 | 4,969 µs | 6,087 µs | 40% |
| throttlr SlidingWindow | 12,810 | 4,984 µs | 5,916 µs | 40% |
| throttlr SlidingLog | 6,834 | 9,476 µs | 13,715 µs | 40% |
| limits FixedWindow | 15,952 | 2,958 µs | 6,011 µs | 40% |
| limits SlidingWindowCounter | 15,461 | 3,006 µs | 7,508 µs | 40% |
| limits MovingWindow | 15,033 | 3,165 µs | 6,507 µs | 40% |

## Reproducing

```bash
uv run python benchmarks/bench.py                            # memory only
uv run python benchmarks/bench.py --redis redis://localhost:6379/0
```

The Redis database is flushed between scenarios: use a disposable one. Options:
`--ops` (requests per run, default 20,000), `--concurrency` (default 64) and
`--repeats` (runs per scenario, the median is kept; default 3).
