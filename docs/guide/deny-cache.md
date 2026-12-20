# Deny-cache

When a client hammers an endpoint (a scraper, a retry loop gone wrong, an
attack), almost all of its requests are denied, and with Redis each of them
still costs a round trip just to hear "no" again. The denial already says when
the client may come back: `retry_after`. A **deny-cache** remembers that in
the process and answers locally until then.

```python
from throttlr import DenyCache, Limiter
from throttlr.backends import RedisBackend

backend = RedisBackend.from_url("redis://localhost:6379/0")
limiter = Limiter(backend, deny_cache=DenyCache())
```

Nothing else changes: `hit`, `enforce`, the decorator, reservations and the
HTTP integrations all go through it.

## It changes no decision

The cache never invents a denial. It only repeats one the backend gave, and
only for as long as it is certain:

- Every algorithm guarantees that a request of the same cost, or a larger one,
  is denied until `retry_after` has passed, whatever other traffic does in
  between. Other traffic only consumes more. A property test checks this for
  all five algorithms, and another one checks that a limiter with a
  deny-cache admits exactly the same requests as one without.
- A request that costs less than the denied one may fit earlier, so it goes
  to the backend.
- Entries are kept **per rate**. When `"10/second; 1000/day"` is denied by
  the daily rate, any limit that includes `1000/day` for that key is denied
  locally. A limit without it still asks the backend.

There is one exception: a **refund** from a [reservation](reservations.md)
can free capacity before `retry_after`. A refund made through the same limiter
clears the affected entries. A refund made by another process is not seen
here, so its client may be denied locally for at most the rest of its
`retry_after`.

A `reset`, or a refund, that runs while a request is in flight is handled too:
a denial the backend decided before it is not stored.

## During an outage

The cache is consulted before the backend and its circuit breaker. Clients
that were blocked before Redis went down stay blocked, with their real
`retry_after`, even under `on_backend_error="allow"`. Only clients the cache
knows nothing about get the [failure policy](failures.md). Fail open thus
stops being a gift to whoever was being throttled.

## Memory and processes

The cache lives in the process. Each worker learns denials on its own, so with
N workers a blocked client reaches Redis up to N times per `retry_after`
instead of once per request.

Memory is bounded by `max_size` (10,000 denied rates by default). When the
cache is full, the oldest entry makes room for the new one. Expired entries
are dropped when read. A cache that is too small only means more requests go
to the backend, never a wrong decision.

```python
DenyCache(max_size=100_000)
```

One cache can be shared by several limiters: entries are keyed by storage key,
which includes the limiter's prefix and algorithm.

## Is it worth it?

With the memory backend, no: the backend is already a dictionary lookup. With
Redis it removes a network round trip from every request by an
already-blocked client, which is exactly the traffic that grows during an
attack. Hooks and metrics report these decisions with `cached=True` (label
`cached="true"`), so you can see how much traffic the cache absorbs.
