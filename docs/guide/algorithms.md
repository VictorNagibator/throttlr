# Algorithms

An algorithm decides how a rate is counted. Pick one per limiter:

```python
from throttlr import GCRA, Limiter

limiter = Limiter(algorithm=GCRA())
```

All five work with every backend and every feature: compound limits, weighted
cost, reservations, shadow mode and HTTP headers.

| Algorithm | State per key | Behaviour | Good for |
|---|---|---|---|
| [`TokenBucket`][throttlr.TokenBucket] (default) | 2 numbers | Bursts up to the limit, then a steady rate | General API limits |
| [`GCRA`][throttlr.GCRA] | 1 number | The same decisions as the token bucket | The same, with the smallest footprint in Redis |
| [`SlidingWindow`][throttlr.SlidingWindow] | 3 numbers | Weighted estimate of the last period; no boundary burst | Per-period quotas ("1000/hour") at high volume |
| [`SlidingLog`][throttlr.SlidingLog] | up to `limit` entries | Exact: no interval of one period exceeds the limit | Small, strict limits: logins, password resets |
| [`FixedWindow`][throttlr.FixedWindow] | 2 numbers | Counter reset at window boundaries; allows 2x bursts at the edge | The cheapest option, when edge bursts are acceptable |

## How to choose

**Start with the default, the token bucket.** For a rate of `10/minute` it
holds up to 10 tokens and refills one every 6 seconds. A client that was idle
can send 10 requests at once, then one every 6 seconds. That is what most APIs
want: smooth on average, tolerant of short spikes.

**GCRA** makes exactly the same decisions with a single number per key. Choose
it when you store millions of keys in Redis.

**Sliding window** suits quotas read as "at most N in the last period", where
a client spending its whole quota in a burst is fine but the window must not
reset all at once. It weighs the previous window's count by how much of it
still overlaps the last period, which is an estimate: accurate for steady
traffic, slightly off for very bursty traffic.

**Sliding log** is exact: it stores the time of every admitted unit, so no
interval of one period ever holds more than the limit. Memory grows with the
limit, so keep it for small limits where precision matters, such as
`5/15 minutes` on a login form.

**Fixed window** counts per calendar window (`10:00:00` to `10:01:00`, and so
on). It is the cheapest, but a client can send the full limit at the end of
one window and again at the start of the next: twice the limit in a moment.

### Where windows start

Fixed and sliding windows are cut into consecutive periods counted from the
clock's zero, and that zero depends on the backend:

- **Redis** counts server time from 2025-01-01 00:00 UTC. Any period that
  divides a day evenly (a second, a minute, an hour, a day) therefore starts on
  a UTC calendar boundary: `1000/day` resets at midnight UTC.
- **Memory** uses `time.monotonic()`, whose zero is arbitrary (often the
  machine's boot time). Windows have the right length, but `1000/day` resets at
  some fixed time of day that has nothing to do with the calendar, and changes
  after a reboot.

Do not promise users a calendar reset ("your quota renews at midnight") unless
you run on Redis. The token bucket, GCRA and sliding log have no windows, so
this does not affect them.

## What is guaranteed

Every algorithm is covered by property-based tests that check its guarantees
on thousands of random request patterns:

- an upper bound on admitted traffic over any interval;
- an honest `retry_after`: retrying after exactly that long succeeds, if
  nothing else was charged in between;
- GCRA's equivalence to the token bucket.

The Redis scripts are compared with the Python implementations on random
traffic (a parity test), so the two cannot silently diverge. See design notes
[D11](../design.md#d11-python-algorithms-are-the-reference-lua-scripts-are-checked-against-them)
and [D16](../design.md#d16-gcra-decides-in-token-units).

## Your own algorithm

An algorithm is anything that implements the [`Algorithm`][throttlr.Algorithm]
protocol: a pure, deterministic transition from the stored state, a rate, a
cost and the time to a decision and the state to store. No I/O, no clock, no
locks: the backend makes the transition atomic. A custom algorithm works with
the memory backend as is. `RedisBackend` runs each algorithm as a Lua script
that ships with throttlr, so it supports only the five built-in ones and
raises `ValueError` for anything else.
