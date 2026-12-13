# Rates and compound limits

A [`Rate`][throttlr.Rate] is `limit` units of cost per `period` seconds. It is
a plain frozen value: it knows nothing about storage or algorithms.

## Writing rates

Everywhere a limiter takes rates, it accepts strings, `Rate` objects or
iterables of them (the [`RateSpec`][throttlr.limiter.RateSpec] type).

```python
from datetime import timedelta
from throttlr import Rate

Rate.parse("10/second")  # 10 per second
Rate.parse("10/s")  # the same
Rate.parse("100 per 5 minutes")  # 100 per 300 seconds
Rate.parse("100/5m")  # the same
Rate.parse("1/1.5s")  # fractional periods work
Rate(100, 60)  # 100 per 60 seconds
Rate.per(5, timedelta(hours=1))  # from a timedelta
```

Units are `ms`, `s`, `m`, `h` and `d`, with their long and plural spellings
(`sec`, `second`, `seconds`, `min`, `minutes`, `hr`, `hours`, `day`, `days`),
in any case. A malformed string raises
[`RateParseError`][throttlr.RateParseError], which is also a `ValueError`.

`str(rate)` gives the canonical short form (`"100/5m"`), which parses back to
the same rate.

!!! tip "Cost is not always one request"
    The unit of a rate is abstract: one request by default, but it can just as
    well be LLM tokens, bytes or credits. Pass `cost=` to charge more than one
    unit per call: `await limiter.hit("team:7", "200000/minute", cost=4_000)`.
    A cost larger than the smallest limit could never pass, so it raises
    `ValueError` instead of being denied.

## Compound limits

Real policies usually combine rates: a short one against bursts and a long one
as a quota. Separate them with `;` or `,`, or pass several rates:

```python
await limiter.hit("user:42", "10/second; 1000/day")
await limiter.hit("user:42", Rate(10, 1), Rate(1000, 86_400))  # the same
```

A compound limit is **atomic**: the request passes only if every rate admits
it, and then it is charged to every rate. If any rate denies it, nothing is
charged anywhere.

Checking rates one after another, as most libraries do, has two flaws. A
request denied by the daily rate has already spent per-second capacity, so a
client stuck on its daily quota keeps draining the short limit. And two
concurrent requests can interleave between the checks, so together they pass
where only one should. throttlr evaluates all rates first and commits them in
one step: under a lock in memory, in one Lua script (one round trip) in Redis.
[Benchmarks](../benchmarks.md#compound-limits) show the difference.

## The binding rate

A compound limit still returns one [`RateLimitResult`][throttlr.RateLimitResult].
It describes the **binding** rate, the one the client should pay attention to:

- if the request was denied: the denying rate with the longest
  `retry_after`, since waiting any less would be pointless;
- if it was admitted: the rate closest to running out.

`result.rate` tells which rate that is, and the HTTP integrations report it
in the `RateLimit` header while listing every rate in `RateLimit-Policy`.

## Keys

The key says *who* is limited. It is any non-empty string that does not
start with `}` (see [Redis Cluster](backends.md#redis-cluster)); prefixes such as
`user:`, `ip:` or `login:` keep different limits on the same id apart.
Storage keys are built as `<prefix>:{<key>}:<algorithm>:<rate>`, so:

- one key with different rates gets one counter per rate;
- `Limiter(prefix=...)` (default `"throttlr"`) separates applications that
  share one Redis;
- changing the algorithm starts from fresh counters instead of misreading the
  old state.

Keys end up in Redis, where anyone who can list keys sees them. Do not put
secrets such as API keys into them as they are: hash them first, as
[`by_header`][throttlr.integrations.starlette.by_header] does.
