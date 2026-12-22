# Design notes

This document records *why* throttlr is built the way it is. Each decision is
short, ADR-style: context → decision → consequences. New significant decisions
get appended here in the same PR that implements them.

## Goals

1. **Correct under concurrency.** No check-then-act races, ever. A limit of N
   lets through at most N, even with 1000 parallel requests across 10 hosts.
2. **Production-honest.** Backends fail, clocks drift, limits need tuning. The
   library has explicit answers for each of these instead of leaving them to
   the user.
3. **Pleasant to use and to test.** Small typed API, deterministic tests.

## Non-goals

- Being a full API gateway (auth, quotas billing, dashboards).
- Supporting every storage backend. In-memory and Redis cover the vast
  majority of deployments; the backend protocol stays open for others.
- Python < 3.10.

---

## D1. Async-first, zero required dependencies

**Context.** Modern Python web services (FastAPI, Starlette, Litestar, aiohttp)
are async. A sync-first library forces those users onto thread pools or a
second, less tested code path.

**Decision.** The primary API is `async`. The core package depends on nothing;
Redis and framework integrations are optional extras (`throttlr[redis]`,
`throttlr[fastapi]`).

**Consequences.** Tiny install footprint and no dependency conflicts. A sync
facade may be added later as a thin wrapper, never as a parallel implementation.

## D2. Algorithms and backends are separate, connected by protocols

**Context.** "N algorithms × M backends" is a classic combinatorial trap.

**Decision.** An *algorithm* describes the state transition (what is stored,
how a hit changes it). A *backend* executes that transition atomically: with a
lock-free single-threaded step in memory, with a Lua script in Redis. Both are
`typing.Protocol`s, so third parties can plug in without inheriting from us.

**Consequences.** Every algorithm gets a pure-Python reference implementation
that the property-based tests compare the Redis version against.

## D3. Atomic compound limits

**Context.** Real policies are compound: "10/second *and* 1000/day". Checking
the rates sequentially has two flaws: (a) a request denied by the second rate
has already consumed capacity of the first; (b) concurrent requests can
interleave between the checks.

**Decision.** `Limiter.hit()` accepts several rates. The backend evaluates all
of them first and commits all of them only if every one allows the request, in
one atomic step (one Lua script, one round-trip).

**Consequences.** Slightly more complex scripts. All keys of a compound check
must live in one Redis Cluster slot, which is solved with hash tags
(`{user:42}:1s`, `{user:42}:1d`).

## D4. Reservations for unknown cost

**Context.** LLM APIs are priced and limited by tokens, and the exact count is
only known after the response arrives. Charging an estimate is inaccurate;
charging afterwards lets a burst of concurrent requests overshoot the limit.

**Decision.** `reserve(key, rate, cost=estimate)` charges the estimate up
front (so concurrent requests see it immediately), and `commit(actual)` later
applies the signed difference. A reservation that is never committed (e.g. the
handler crashed) keeps the estimate: the safe default.

**Consequences.** Every algorithm implements `adjust(state, rate, delta, now,
charged_at)` next to `evaluate`, in Python and in Lua, and backends apply it
atomically across all rates and always commit:

* An extra charge is never refused (the work is done). It may put the quota
  in debt, so `remaining` is clamped at zero everywhere.
* Windowed algorithms refund only into the window that was charged; a refund
  for a window that is over is dropped. The sliding log takes the refund off
  the entry logged at `charged_at`. These are exact: the state ends up as if
  the actual cost had been charged.
* `charged_at` must be in the backend's own time (Redis server time), so
  `Backend.apply` returns it alongside the results (`Outcome.now`).

A correction is not idempotent. If its reply is lost, the caller cannot tell
whether it was applied, and a retried `commit` may apply it twice. Preventing
that needs a marker per reservation next to the state, written by the same
script: another key and another write for every commit, to cover a rare
failure. The guide documents the risk instead.

Token bucket and GCRA trade exactness for constant state. A refund returns
tokens even if the refill would have topped the bucket up in the meantime,
so after an idle stretch a client can burst by up to the refunded amount
over capacity. The sustained rate is never exceeded, and a property test
checks the precise bound (plain-hit bound plus refunds committed in the
interval). Exact refunds would need the bucket's level history since every
open reservation, which is O(limit) state for the default algorithm, and a
conservative refund (minus the refill since the charge) would swallow most
refunds under load, which is exactly when they matter.

## D5. Server-side time for distributed backends

**Context.** If every app host passes its own `time.time()` to Redis, a host
whose clock runs 30 seconds behind effectively gets a bigger quota.

**Decision.** Redis scripts read time with the `TIME` command. In-memory
backends use an injectable `Clock` (monotonic by default, `ManualClock` in tests).

Server time is counted from 2025-01-01 UTC rather than the Unix epoch: smaller
numbers keep more sub-second precision in doubles (about 7.5e-9 s instead of
2.4e-7 s at the end of 2026). This matters for GCRA, whose state is an absolute
time. The new epoch is a midnight, so window alignment is unchanged.

## D6. Explicit failure policy

**Context.** When Redis is unreachable, there is no universally right answer:
a login endpoint should fail closed (deny), a public catalogue should fail open
(allow).

**Decision.** `on_backend_error="allow" | "deny" | "raise"` is a required
decision at the limiter level (default: `"raise"`, so nobody gets a silent
behaviour they did not choose). A circuit breaker stops hammering a dead
backend and probes it periodically.

**Consequences.**

* Only `BackendError` triggers the policy. A `ValueError` for a bad argument,
  a cancellation or a bug in a custom backend propagates unchanged: those are
  not outages, and swallowing them would hide them.
* A result produced by the policy has `degraded=True`. The quota is unknown,
  so it reports nothing it cannot back up: `limit` is that of the most
  restrictive rate, `remaining` is `0`, `reset_after` is `0`. A fail-closed
  result asks the client to come back when the backend is probed again: the
  rest of the breaker's cooldown, or a full cooldown if the circuit is not
  open yet. `enforce()`, the decorator and `async with reserve(...)` treat a
  degraded denial like any other (`RateLimitExceeded`).
* The policy needs an error to act on. redis-py 5 to 7 has no socket timeout
  by default, so a server that accepts the connection and never answers would
  hang the request forever. `RedisBackend.from_url` therefore defaults
  `socket_timeout` and `socket_connect_timeout` to 5 s (redis-py 8.2's own
  default) unless given as keywords or in the URL; `None` for both still means
  no timeout. When the caller sets only `socket_timeout`, the connect timeout
  is left to redis-py: versions 5 to 7 reuse `socket_timeout` for it, which a
  5 s default would silently lengthen. A client passed to the constructor is
  left untouched.
* Scripts are not idempotent: if a reply is lost after Redis ran the script, a
  retry charges again. `from_url` therefore pins redis-py to no retries on a
  single server, unless the caller sets a retry option. `Redis(host=...)`
  retries by default since redis-py 6, which the guide warns about; a borrowed
  client is not changed. A cluster client keeps its retries, because it needs
  them to follow a failover, at the price of a rare double charge.
* The HTTP integrations send no quota headers for a degraded result (they
  would be invented) but keep `429` with `Retry-After` for a degraded denial.
* Reservations: a fail-open reservation charged nothing, so its `commit()` is
  a no-op (as for a shadow would-be denial); a fail-closed one is denied. A
  failing `commit()` of a real reservation always raises `BackendError` and
  stays open for a retry: the policy decides admissions, and a commit is not
  one.
* `CircuitBreaker(failure_threshold=5, recovery_timeout=10.0, clock=...)`:
  after `failure_threshold` *consecutive* `BackendError`s the circuit opens and
  calls fail at once with `CircuitOpenError` (a `BackendError`, so the policy
  handles it like any outage) without touching the backend. After
  `recovery_timeout` seconds one call is let through as a probe (half-open)
  while the others still fail fast; its success closes the circuit, its
  failure reopens it for another cooldown. A cancelled probe counts as
  neither. Commits go through the breaker too: it protects the backend from
  every call.
* Every limiter has a breaker, its own by default. Several limiters that share
  a backend should share one breaker (`breaker=`), so that one opened circuit
  covers them all. The breaker takes a `Clock`, so tests drive it with
  `ManualClock`. In-process state is enough: each process judges for itself
  whether it can reach the backend.
* Logging goes to the `throttlr.failure` logger: each real backend failure the
  policy absorbs at WARNING, with the exception; breaker transitions at
  WARNING (open) and INFO (half-open, closed). Calls short-circuited by an
  open circuit are not logged one by one: during an outage that would flood
  the logs with the same message.
* Shadow mode and the policy are independent. A degraded result of a shadow
  limiter has `shadow=True` too, so a fail-closed denial lets the request
  through like any would-be denial; `"raise"` still raises. A shadow limiter
  meant to be harmless should use `on_backend_error="allow"`.

## D7. Shadow mode

**Context.** Introducing a limit on a live system is risky: you don't know how
many legitimate users you will block.

**Decision.** `Limiter(shadow=True)` runs the full algorithm, records the
would-be decision in `RateLimitResult` (`shadow=True`, `allowed` is the real
verdict), logs every would-be denial to the `throttlr.shadow` logger, but
never blocks: `enforce()`, the decorator, `async with reserve(...)` and the
HTTP integrations let every request through.

**Consequences.**

* State is stored exactly as when enforcing, under the same keys. A would-be
  denial charges nothing, as a real denial would, so the counters simulate the
  enforced system rather than the unthrottled one; the verdicts match what
  enforcement would decide, request by request (a unit test checks this).
  Turning shadow mode off continues from the same counters. A shadow limiter
  that shares a backend with an enforcing one over the same keys and rates
  needs its own `prefix`.
* `allowed` keeps the real verdict, so code that calls `hit()` and blocks on
  `allowed` itself has to check `shadow` as well. The alternative, reporting
  `allowed=True` in shadow mode, would hide the very thing being measured
  from the caller and from anything built on the result.
* The HTTP integrations send no `429` *and no quota headers* in shadow mode.
  A client that honours `RateLimit: r=0` would slow down, which enforces the
  limit by other means and makes the measurement look better than it is.
* A shadow reservation that would have been denied runs its body (that is
  the point), charges nothing, and its `commit()` is a no-op: charging the
  work afterwards would make the counters diverge from the enforced system.
* Logging is shadow mode's own signal. Counting would-be denials is the job of
  the general metrics hooks (D19), where they are events with
  `result.shadow=True`; shadow mode has no callback of its own.

## D8. Results mirror the IETF RateLimit headers

**Context.** The IETF `RateLimit` header fields draft standardises how servers
announce quota (limit, remaining, reset).

**Decision.** `RateLimitResult` has exactly the fields needed to produce those
headers and `Retry-After`, with validated invariants (`remaining >= 0`, an
allowed result has `retry_after == 0`).

## D9. Algorithm state is a flat tuple of floats

**Context.** Each algorithm needs a little state (a counter and a window, a
token count and a timestamp). Per-algorithm state classes would make the
backend protocol generic and complicate serialisation.

**Decision.** State is `tuple[float, ...]` and each algorithm documents its
layout. Fixed window stores the window *index* (a whole number) rather than its
start time, so equality checks are exact despite float arithmetic. Float
comparisons in token arithmetic use a tolerance of `1e-9`.

**Consequences.** The same layout maps directly onto Redis values, so the Lua
scripts and the Python reference implementations stay easy to compare.

## D10. Impossible costs are programming errors

**Context.** A request with `cost` greater than the limit can never be admitted.
Returning "denied" would make the client retry forever.

**Decision.** `Limiter` raises `ValueError` when `cost` exceeds the smallest
rate's limit, or is not a positive integer.

**Consequences.** A cost computed from an HTTP request is client-controlled,
so a `ValueError` there would be a `500` any client can trigger. The HTTP
integrations therefore check a cost that came from a callable *before*
calling `hit()`: an int outside `1..smallest limit` is a `400` ("Invalid
request cost") that consumes nothing and sends no quota headers; a non-int is
still a `TypeError` (a bug in the callable). `ValueError` is deliberately not
caught around `hit()`, which would also hide an invalid key. In shadow mode
(D7) the request passes untouched and is not counted. Fixed costs are still
validated at startup and direct `Limiter` calls are unchanged.

## D11. Python algorithms are the reference, Lua scripts are checked against them

**Context.** Every algorithm exists twice: in Python (memory backend) and in
Lua (Redis). Two implementations of the same arithmetic drift apart sooner or
later: a `<` instead of `<=`, a different rounding.

**Decision.** The Lua code mirrors the Python code line by line, and a
property-based *parity* test sends identical random traffic through both
backends and requires identical decisions. To make Redis deterministic for that
test, `RedisBackend` accepts an optional `clock` that replaces server time.
It is documented as test-only; production always uses `TIME` (D5).

**Consequences.** Deliberately introducing an off-by-one into a script makes
the parity test fail with a minimal counterexample within seconds.

## D12. One script per algorithm, shared driver

**Context.** The all-or-nothing logic, time source and reply format are the
same for every algorithm; only the transition differs.

**Decision.** Each `<algorithm>.lua` defines local `evaluate()` and `adjust()`
functions that take the stored state and return the decision with the state to
store, like their Python counterparts; `_main.lua` holds the shared driver,
which reads and writes the state. They are concatenated once, when the script
is first used. Numbers travel as packed doubles both ways (D18).

## D13. HTTP integration: headers name every policy

**Context.** Clients need to know *which* limit they are hitting. The legacy
`X-RateLimit-*` trio can only describe one number, which is ambiguous for a
compound limit.

**Decision.** Default to the IETF draft fields: `RateLimit-Policy` lists every
rate (`"10/m";q=10;w=60, "1000/d";q=1000;w=86400`) and `RateLimit` reports the
binding one. Results therefore carry their `rate`. All durations are rounded
*up* and `Retry-After` is at least 1, because rounding down tells clients to
come back too early and guarantees another rejection.

**Consequences.** The header builder is framework-agnostic, so future
integrations (Litestar, aiohttp, Django) reuse it.

## D14. Security defaults in key functions

**Context.** Rate limit keys end up in Redis key names, which show up in
`SCAN` output, monitoring and logs.

**Decision.** `by_header` stores a SHA-256 prefix of the header value, never the
value itself. `by_ip` uses the direct peer address and deliberately ignores
`X-Forwarded-For`, which any client can forge; deployments behind a proxy
configure their ASGI server to trust it instead.

## D15. The middleware is raw ASGI

**Context.** Starlette's `BaseHTTPMiddleware` is convenient but changes how
responses are streamed and how context variables propagate.

**Decision.** `RateLimitMiddleware` implements the ASGI callable directly,
wrapping `send` only to add headers to `http.response.start`. Streaming
responses pass through untouched (covered by a test).

## D16. GCRA decides in token units

**Context.** GCRA is usually written as a pure time comparison: admit if
`max(tat, now) + cost * T - period <= now`. That is the same rule as a token
bucket, but its float rounding happens in seconds while the token bucket's
happens in tokens, so the two would disagree on borderline requests, and
`remaining` would need its own tolerance.

**Decision.** GCRA converts its debt (`tat - now`) into tokens already spent and
applies the token bucket's comparison, with the same `EPSILON`. The state is
still a single timestamp.

**Consequences.** Users can switch between `TokenBucket` and `GCRA` without any
change in behaviour, only in storage; a property test on exactly representable
traffic checks that they agree on every field of every decision.

## D17. The sliding log is a flat list in the state

**Context.** The textbook Redis sliding log is a sorted set per key. Every
other algorithm keeps its state in the same place, through the same driver
(D18), and the state model (D9) is a flat tuple of floats.

**Decision.** The log is a flat `(time, cost, time, cost, ...)` tuple, stored
like any other state. Same-instant requests merge into one entry.

**Consequences.** No special case in the driver or the memory backend, and the
parity test covers it like any other algorithm. Reading the log is
O(entries), but so is a sorted set cleanup, and the log is bounded by `limit`:
the algorithm is documented as the choice for small, strict limits.

## D18. Redis state and script arguments are packed doubles

**Context.** The first scripts kept state in a hash (`HMGET`, then `HSET` and
`PEXPIRE`) and exchanged numbers as text. Profiling inside Redis
(`INFO commandstats`) showed where the time went: formatting one double with
the 17 digits that make it exact (`%.17g`) costs about 2 µs, as much as a
whole `GET`; parsing text back is not free either; and a sliding log of 50
entries spent most of its 80 µs turning text into numbers and back.

**Decision.** A key holds the algorithm state (the Python `State` tuple) as
packed little-endian doubles in a plain string: one `GET` reads it, one
`SET ... PX` writes it with its expiry. Script arguments and replies are
packed doubles too, with NaN for "absent". The client reads replies with
`NEVER_DECODE`, so a client created with `decode_responses=True` still works.
Long states are packed in chunks, because `struct` passes values on the Lua
stack.

**Consequences.**

* Server time per decision fell by about 15% on average (6 to 23% depending
  on the algorithm and on whether the request is admitted), and by 60% for a
  full sliding log; the client parses one binary string instead of text. The remaining fixed cost is mostly calling a script at all and `TIME`,
  which D5 requires.
* Doubles are exact, so the parity test (D11) is unaffected, and an
  integration test checks that the stored bytes are exactly the `State` the
  Python algorithm returns.
* State is not readable with `redis-cli HGETALL`. Decode it with
  `struct.unpack(f"<{len(raw) // 8}d", raw)`.

## D19. Hooks: one event per operation, synchronous, dependency-free

**Context.** Limits need to be observable: how often each one denies, what a
shadow limit would deny, how often the failure policy decides because Redis is
down, how long the backend takes. Users run Prometheus, OpenTelemetry,
StatsD or their own logging, and the core has no dependencies (D1).

**Decision.** `Limiter(hooks=[...])` takes plain callables that receive a
frozen `LimitEvent` after every operation: `hit` (which `enforce`, the
decorator and the HTTP integrations go through), `reserve`, and a
reservation's `commit` or `cancel`. The event carries the operation, the key,
the rates, the cost, the result (or `None` if the operation failed without a
decision), the backend error if any, and the time spent in the backend. The
Prometheus and OpenTelemetry hooks are optional integrations
(`throttlr[prometheus]`, `throttlr[opentelemetry]`).

**Consequences.**

* Hooks are synchronous. Metrics clients are synchronous and cheap; an async
  hook would add an await to every request for nothing, and slow work belongs
  in the user's own queue anyway.
* A hook that raises is logged to `throttlr.hooks` and skipped, and the other
  hooks still run: observing a limit must never break it.
* An operation that never reached a decision for a reason other than the
  backend (invalid arguments, cancellation) reports nothing: it is a bug or a
  disconnect, not a rate limit event.
* Without hooks the limiter does not even read the clock: the request path
  costs the same as before (measured on the memory backend). One no-op hook
  costs about 1.5 µs per call, mostly building the event.
* The ready-made metrics never use the key as a label, since it is unbounded.
  They label by the hook's name (`metrics.hook("api")`), the operation, the
  rates (`"10/s; 1000/d"`, bounded when rates come from configuration) and the
  outcome, plus `shadow` and `degraded`. Prometheus refuses to register a
  metric twice, so the metrics live in one `PrometheusMetrics` object and each
  limiter gets a lightweight hook from it.
* `duration` covers the backend call, failed attempts included, and is `0.0`
  when the backend was not called (an open circuit, or a commit with nothing
  to correct); the histograms skip those, so an outage does not drag the
  latency distribution to zero.
* Tracing spans are not created: a span per rate limit check is mostly noise,
  and a hook that wants one can add an event to the current span itself.

## D20. The deny-cache repeats denials, per rate, until retry_after

**Context.** A client that is over its limit and keeps sending (a scraper, a
broken retry loop, an attack) costs a Redis round trip per request, only to be
denied again. That traffic is the part that grows under load.

**Decision.** An opt-in, in-process `DenyCache` (`Limiter(deny_cache=...)`)
records every denied rate of a backend decision, keyed by storage key, with
the denied cost and a local deadline of `now + retry_after`. A later request
is denied locally if any of its rates has a live entry for the same cost or
less; otherwise it goes to the backend as usual.

**Consequences.**

* It relies on `retry_after` being tight, not just sufficient: no algorithm
  admits a request of the same cost or more before it, since other traffic
  only consumes capacity. A property test checks this for every algorithm,
  and another replays random traffic through limiters with and without a
  cache and requires identical decisions.
* Entries are per rate rather than per call: a denial by `1000/day` also
  answers a later call with a different short rate, or with the daily rate
  alone, which a cache keyed on the whole call would miss. When several
  cached rates apply, the longest `retry_after` is reported, as `_combine`
  does for backend results. For a request that costs more than the cached
  one, `retry_after` is a lower bound.
* Refunds are the one way capacity comes back early. A commit through the same
  limiter clears the entries of its rates (any commit, which is simpler and
  only conservative). A refund by another process is invisible here, so its
  client may be denied locally for the rest of its `retry_after` at worst.
* A denial is a copy of backend state, so it must not outlive a reset or
  refund that happened while the request was in flight, in either order.
  `DenyCache.token()` is read before the backend call (one integer read) and
  passed to `store`, which skips rates forgotten since: `forget` bumps a
  counter and leaves a per-key tombstone. Tombstones are bounded by
  `max_size`; dropping one raises a floor that refuses every older token, so
  the cost of the bound is more backend calls, never a stale denial. `clear`
  raises the floor. `token` is optional in `store`, so custom callers keep
  the old behaviour.
* Degraded denials are never cached: they come from the failure policy, not
  from a count. The cache is consulted before the circuit breaker, so known
  denials stay accurate during an outage, even under fail-open.
* Memory is bounded by `max_size`. When full, the oldest entry is dropped
  without scanning for expired ones: under attack the cache is full of live
  entries, and a scan per denial would cost O(n). Expired entries are
  dropped when read. Eviction only sends more requests to the backend.
* Local time comes from the cache's own clock (monotonic by default). Only
  durations are compared, so it need not agree with the Redis server clock.
* Hooks report cached decisions with `cached=True` and `duration=0.0`; the
  metrics carry a `cached` label.

## D21. Redis Cluster: one key, one slot

**Context.** A compound limit is atomic because one script reads and writes
every rate. In Redis Cluster a script may only touch keys of one slot, and
redis-py refuses to send a multi-key command whose keys hash to different
slots.

**Decision.** Storage keys put the caller's key in a hash tag,
`<prefix>:{<key>}:<algorithm>:<rate>` (the layout has been there since the
first Redis backend), so only the key decides the slot. `RedisBackend` accepts
a `redis.asyncio.RedisCluster` client (`from_url(..., cluster=True)`); the
scripts and the protocol are unchanged.

**Consequences.**

* All rates of one key share a node; different keys spread over the cluster.
  A hot key cannot be split across nodes, which is the price of atomicity.
  A single node serves far more decisions per second than any one client
  should be allowed.
* A key starting with `}` would make an empty tag (`{}`), and Redis would hash
  each storage key whole. The limiter rejects such keys with `ValueError` on
  every backend, so behaviour does not change between development and a
  cluster; a property test checks that every other key keeps all rates of a
  call in one slot. Braces elsewhere in a key are harmless: the tag ends at
  the first `}`, the same for every rate. The prefix may contain no braces.
* redis-py routes `EVALSHA` by its keys, follows `MOVED`/`ASK` and retries
  `TRYAGAIN` during resharding. `NOSCRIPT` is per node and handled as before,
  by falling back to `EVAL`. Cluster client errors (`RedisClusterException`)
  do not derive from `RedisError`, so the backend maps both to
  `BackendError`, and the failure policy applies to them.
* `clear()` relies on redis-py: `scan_iter` visits every primary, and `UNLINK`
  of many keys is split by slot.
* The deny-cache and the circuit breaker work per process, as before. The
  breaker sees the cluster as one backend: a dead node opens it for all keys,
  including the keys on healthy nodes. Per-node breakers would need slot
  information the backend protocol does not expose. Revisit this if partial
  outages turn out to matter.
* CI starts three primaries in one container on the host network and runs the
  cluster tests there: keys on every node, concurrency, parity with the
  memory backend, script reloading, `clear()` and decoded clients.

## D22. Peek reports the quota before the charge

**Decision.** `Limiter.peek(key, rates, cost)` writes nothing. Per rate, its
verdict and `retry_after` come from `evaluate(cost)`, as for a hit, but its
`remaining` and `reset_after` come from `adjust(0)`: the quota as it is now,
before any charge. `Limiter.reset(key, rates)` deletes the storage keys of
those rates.

**Why.** A hit reports what is left *after* its own charge. Peek is there for
`/quota` endpoints and usage pages, which must show a fresh `"10/minute"` limit
as 10 left, not 9. An adjustment by zero is already defined by every
algorithm, in Python and in Lua, and it leaves the state unchanged, so peek
needs no new per-algorithm code: `peek_result` combines the two decisions, and
the Lua driver's peek mode does the same. The parity tests mix peeks into the
random traffic.

**Consequences.**

* The answer is a snapshot. Concurrent requests may change the quota right
  after it, so peek must never be used to decide and then `hit` without
  checking the hit's own result.
* Peek bypasses the deny-cache and sends no hook events: it decides nothing.
  The failure policy and the circuit breaker apply as for a hit.
* Reset needs the rates, because storage keys include the algorithm and the
  rate. Finding a key's state without them would mean a `SCAN` of the whole
  keyspace. Reset always raises on backend failure: silently doing nothing
  would leave a client blocked that an operator meant to unblock. The
  deny-cache forgets the rates before the backend call (a failed reset leaves
  no stale denial) and again after it, successful or not: a hit denied by the
  old state while the reset was in flight would otherwise be cached for its
  whole `retry_after`. A hit decided before the reset but answered after it is
  refused by the token described in D20.
* `Backend` gains `peek` and `reset`, which custom backends must implement.

## D23. The sync API drives the async limiter

**Decision.** `SyncLimiter` wraps an ordinary `Limiter` and runs its coroutines
to completion. With the exact `MemoryBackend` class, it drives each coroutine
inline with a single `send(None)`, in the calling thread. With any other
backend, it submits the coroutines to an event loop of its own, which runs in
a daemon thread started on first use. The Flask and Django integrations take
a `SyncLimiter`.

**Why.** A second, synchronous implementation of the limiter, the breaker, the
reservations and the Redis backend would double the code that holds the
guarantees, and the parity tests would have to cover both. The limiter awaits
nothing but its backend, and the memory backend awaits nothing at all, so the
inline path needs no loop and adds no measurable cost. Over the network, a
thread switch costs little next to a Redis round trip. One loop per sync
limiter also means one connection pool for all the threads of a WSGI server.

**Consequences.**

* An asyncio Redis client is bound to the loop it first ran on, so a sync
  limiter needs a backend of its own.
* Subclasses of `MemoryBackend` go through the loop, since they may really
  await something. If an inline coroutine ever suspends, it is closed and
  `RuntimeError` is raised instead of hanging.
* A hook that calls back into the same sync limiter would wait for its own
  thread. That call raises `RuntimeError`.
* `close()` never leaves a caller blocked. It cancels the calls still in
  flight on the loop, which raise `RuntimeError("the SyncLimiter was closed
  ...")` in their threads, then shuts down async generators and closes the
  loop. Submitting a call and stopping the loop are serialised by a lock, so
  a call is either accepted before the shutdown (and then cancelled) or runs
  on a fresh loop. Each stage waits at most `timeout` seconds (default 5); a
  call that ignores cancellation is failed from the closing thread, and the
  daemon loop thread is abandoned.
* After a fork, a new loop starts on the first call (the PID is checked), but
  connections opened before the fork belong to the parent.
* Django async views call the sync limiter through `sync_to_async`, so the
  loop is not blocked. Flask runs async views in a loop of its own for each
  request, so blocking there is harmless.

## D24. One HTTP policy, and route keys the client cannot choose

**Context.** Each web integration had its own copy of the rules for invalid
costs, shadow mode, degraded results and headers, and built its own per-route
key. A key that could be escaped was fixed in one integration and stayed open
in another.

**Decision.** `_http.py` decides in framework-neutral terms (`Answer`: a status
or "let through", and headers). An integration only reads the request and builds
the response. A per-route key contains nothing that the client can vary
without bound:

* the route is the template, never the URL; an empty Django pattern, which may
  match every URL, is replaced by the name of the view;
* the method comes from a fixed set. `HEAD` counts as `GET`, since it runs the
  same view, and every non-standard method shares the counter `OTHER`.

**Consequences.** Standard methods keep separate counters, so a read and a
write on one URL do not share a quota. A Django view that does not restrict
its methods therefore has one counter for each of them, which the guide points
out. Options are validated when the limit is created, because a wrong one (an
async `exempt`, a misspelt header style) could otherwise turn off the limit or
its headers without an error.
