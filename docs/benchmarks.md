# Benchmarks

throttlr compared with [`limits`](https://github.com/alisaifee/limits), the
library behind slowapi, on the same machine, the same Redis and the same
client library (redis-py). The script is
[`benchmarks/bench.py`](https://github.com/VictorNagibator/throttlr/blob/main/benchmarks/bench.py); the
[Benchmarks workflow](https://github.com/VictorNagibator/throttlr/blob/main/.github/workflows/benchmarks.yml) runs it on a GitHub
runner against Redis 8, on demand: from the Actions tab, or on a pull request
with the `benchmark` label.

Numbers below: Python 3.13.18 on Linux x86_64, 4 CPUs; throttlr 0.0.1, limits 5.8.0, redis 8.2.0. Shared runners are noisy, and absolute numbers vary from
one runner to the next: compare rows within a table, treat differences under
~10% as noise, and run the script on your own hardware before drawing
conclusions.

## Summary

* **Compound limits are where the libraries differ in behaviour.** throttlr
  charges every rate or none. Checking rates one by one, as code built on
  `limits` does, charges the rates checked before the one that denies: with
  `50/hour; 10/minute`, a burst that got 10 requests through leaves *no* hourly
  quota, and the client is locked out for an hour.
* **On Redis, a compound limit is faster with throttlr** (about 1.1 times):
  one script decides every rate in one round trip, while `limits` makes one
  round trip per rate. Over a real network, where a round trip costs far more
  than on localhost, the gap should widen (not measured here).
* **For a single rate on Redis, `limits` is about 1.15 times faster.** Both
  send one script per decision, but throttlr's does more: it reads Redis time
  (`TIME`) instead of trusting the client clock, and computes `retry_after` and
  the reset time for every rate. The scripts exchange packed doubles rather
  than text, which keeps that extra work small (design note D18).
* **In memory, `limits` FixedWindow is about 3 to 4 times faster**, but both
  take microseconds per decision (3 µs against 9 to 13 µs on this runner),
  which is negligible next to any request handler. `SlidingLog` is the slowest throttlr algorithm by design: it keeps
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
| throttlr TokenBucket | 106,991 | 9 µs | 16 µs | 40% |
| throttlr GCRA | 107,130 | 9 µs | 14 µs | 40% |
| throttlr FixedWindow | 105,320 | 9 µs | 16 µs | 40% |
| throttlr SlidingWindow | 103,102 | 9 µs | 16 µs | 40% |
| throttlr SlidingLog | 54,103 | 19 µs | 28 µs | 40% |
| limits FixedWindow | 289,177 | 3 µs | 5 µs | 40% |
| limits SlidingWindowCounter | 194,669 | 4 µs | 7 µs | 40% |
| limits MovingWindow | 158,801 | 4 µs | 95 µs | 40% |

#### memory, `50/minute`, 64 coroutines

| Contender | Decisions/s | p50 | p99 | Admitted |
|---|---:|---:|---:|---:|
| throttlr TokenBucket | 105,310 | 9 µs | 16 µs | 40% |
| throttlr GCRA | 104,369 | 9 µs | 16 µs | 40% |
| throttlr FixedWindow | 103,756 | 9 µs | 17 µs | 40% |
| throttlr SlidingWindow | 100,888 | 9 µs | 16 µs | 40% |
| throttlr SlidingLog | 53,274 | 18 µs | 42 µs | 40% |
| limits FixedWindow | 291,983 | 3 µs | 4 µs | 40% |
| limits SlidingWindowCounter | 198,641 | 4 µs | 7 µs | 40% |
| limits MovingWindow | 254,716 | 3 µs | 14 µs | 40% |

#### memory, `50/minute; 1000/hour`, 1 coroutine

| Contender | Decisions/s | p50 | p99 | Admitted |
|---|---:|---:|---:|---:|
| throttlr TokenBucket | 70,750 | 13 µs | 22 µs | 40% |
| throttlr GCRA | 70,640 | 13 µs | 23 µs | 40% |
| throttlr FixedWindow | 72,596 | 13 µs | 21 µs | 40% |
| throttlr SlidingWindow | 68,178 | 14 µs | 23 µs | 40% |
| throttlr SlidingLog | 31,401 | 33 µs | 48 µs | 40% |
| limits FixedWindow | 215,240 | 3 µs | 9 µs | 40% |
| limits SlidingWindowCounter | 129,029 | 4 µs | 21 µs | 40% |
| limits MovingWindow | 101,369 | 4 µs | 205 µs | 40% |

#### memory, `50/minute; 1000/hour`, 64 coroutines

| Contender | Decisions/s | p50 | p99 | Admitted |
|---|---:|---:|---:|---:|
| throttlr TokenBucket | 71,001 | 13 µs | 22 µs | 40% |
| throttlr GCRA | 71,255 | 13 µs | 22 µs | 40% |
| throttlr FixedWindow | 72,646 | 13 µs | 22 µs | 40% |
| throttlr SlidingWindow | 67,610 | 14 µs | 23 µs | 40% |
| throttlr SlidingLog | 31,294 | 33 µs | 47 µs | 40% |
| limits FixedWindow | 216,067 | 3 µs | 7 µs | 40% |
| limits SlidingWindowCounter | 132,923 | 4 µs | 15 µs | 40% |
| limits MovingWindow | 180,653 | 3 µs | 17 µs | 40% |

#### Redis, `50/minute`, 1 coroutine

| Contender | Decisions/s | p50 | p99 | Admitted |
|---|---:|---:|---:|---:|
| throttlr TokenBucket | 6,044 | 159 µs | 292 µs | 43% |
| throttlr GCRA | 6,198 | 155 µs | 272 µs | 42% |
| throttlr FixedWindow | 6,208 | 155 µs | 287 µs | 40% |
| throttlr SlidingWindow | 6,153 | 155 µs | 291 µs | 40% |
| throttlr SlidingLog | 5,573 | 170 µs | 349 µs | 40% |
| limits FixedWindow | 7,009 | 135 µs | 247 µs | 40% |
| limits SlidingWindowCounter | 6,809 | 140 µs | 252 µs | 40% |
| limits MovingWindow | 6,772 | 142 µs | 234 µs | 40% |

#### Redis, `50/minute`, 64 coroutines

| Contender | Decisions/s | p50 | p99 | Admitted |
|---|---:|---:|---:|---:|
| throttlr TokenBucket | 9,659 | 6,546 µs | 7,275 µs | 41% |
| throttlr GCRA | 9,716 | 6,515 µs | 7,303 µs | 41% |
| throttlr FixedWindow | 9,587 | 6,577 µs | 7,372 µs | 40% |
| throttlr SlidingWindow | 9,746 | 6,483 µs | 7,413 µs | 40% |
| throttlr SlidingLog | 10,249 | 6,212 µs | 7,238 µs | 40% |
| limits FixedWindow | 11,062 | 5,714 µs | 6,483 µs | 40% |
| limits SlidingWindowCounter | 10,649 | 5,994 µs | 7,070 µs | 40% |
| limits MovingWindow | 10,489 | 6,100 µs | 6,722 µs | 40% |

#### Redis, `50/minute; 1000/hour`, 1 coroutine

| Contender | Decisions/s | p50 | p99 | Admitted |
|---|---:|---:|---:|---:|
| throttlr TokenBucket | 5,631 | 169 µs | 327 µs | 43% |
| throttlr GCRA | 5,631 | 165 µs | 364 µs | 43% |
| throttlr FixedWindow | 5,829 | 165 µs | 300 µs | 40% |
| throttlr SlidingWindow | 5,824 | 166 µs | 259 µs | 40% |
| throttlr SlidingLog | 4,791 | 200 µs | 356 µs | 40% |
| limits FixedWindow | 4,980 | 156 µs | 342 µs | 40% |
| limits SlidingWindowCounter | 4,764 | 158 µs | 400 µs | 40% |
| limits MovingWindow | 4,710 | 160 µs | 390 µs | 40% |

#### Redis, `50/minute; 1000/hour`, 64 coroutines

| Contender | Decisions/s | p50 | p99 | Admitted |
|---|---:|---:|---:|---:|
| throttlr TokenBucket | 8,886 | 7,229 µs | 7,724 µs | 42% |
| throttlr GCRA | 8,884 | 7,232 µs | 7,796 µs | 42% |
| throttlr FixedWindow | 8,947 | 7,122 µs | 8,093 µs | 40% |
| throttlr SlidingWindow | 8,760 | 7,422 µs | 8,232 µs | 40% |
| throttlr SlidingLog | 9,137 | 6,977 µs | 8,198 µs | 40% |
| limits FixedWindow | 7,909 | 6,338 µs | 12,587 µs | 40% |
| limits SlidingWindowCounter | 7,604 | 6,479 µs | 13,290 µs | 40% |
| limits MovingWindow | 7,450 | 6,529 µs | 13,334 µs | 40% |

## Reproducing

```bash
uv run python benchmarks/bench.py                            # memory only
uv run python benchmarks/bench.py --redis redis://localhost:6379/0
```

The Redis database is flushed between scenarios: use a disposable one. Options:
`--ops` (requests per run, default 20,000), `--concurrency` (default 64) and
`--repeats` (runs per scenario, the median is kept; default 3).
