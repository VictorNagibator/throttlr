# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and the project adheres to [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Fixed

- Per-route limits can no longer be escaped by changing the HTTP method. A Django view
  accepts any method by default, and every invented one got a fresh quota: they now share
  one counter. `HEAD` counts as `GET` in the Django, Flask and FastAPI integrations.
- A Django view behind an empty pattern (`re_path("", view)`) no longer gets a new counter
  for every URL. Counters of views with an empty pattern, such as `path("", home)`, start
  over once after the upgrade.
- The Django `rate_limit` decorator works on async class-based views on Python 3.10 and
  3.11, where every request failed with an `AttributeError`.
- An async `exempt` predicate no longer disables the limit. The Starlette middleware awaits
  it; the Flask extension and the Django middleware, which cannot, reject it at startup, or
  raise `TypeError` on the request if only the call reveals an awaitable (a lambda).
- `RedisBackend.from_url` accepts `clear_pattern`. It was passed on to redis-py, and the
  first call failed with a `TypeError`.
- `RedisBackend.from_url` tells redis-py explicitly not to retry commands on a single
  server: a retry after a lost reply charges a request twice. The guide now warns that a
  client built with `Redis(host=...)` does retry by default since redis-py 6.
- An unknown `headers` style (`"IETF"`) raises `ValueError` at startup instead of silently
  sending no headers, and so does a `cost` that is neither an int nor callable
  (`TypeError`), instead of failing on every request.
- `limit(key=...)` rejects a key that is neither a string nor callable when the function is
  decorated. It was ignored, so all callers shared one limit.
- A `key` or `cost` function of the Starlette middleware can read the request body. It
  failed with a `RuntimeError`; the application still receives the body.

## [0.1.3] - 2026-12-21

### Fixed

- The FastAPI `RateLimit` dependency works with FastAPI before 0.123.7 again: every
  route that used it answered `422`.
- Per-route limits in FastAPI no longer share a counter between routers included with
  different prefixes (`include_router(router, prefix=...)` with FastAPI 0.137 or later)
  or between different handlers of mounted applications. A route with an empty path
  (`@router.get("")`) under a prefix with parameters no longer gets a new counter for
  every URL, which let clients escape the limit with FastAPI 0.137 or later. The counters
  of these routes start over once after the upgrade.
- The deny-cache no longer keeps a stale denial when `Limiter.reset()` or a reservation's
  refund runs while another request is in flight; it could block a client for the whole
  `retry_after`. New `DenyCache.token()`, and `DenyCache.store()` takes an optional `token`.
- `RedisBackend.from_url` sets `socket_timeout` and `socket_connect_timeout` to 5 seconds
  unless they are given. redis-py before version 8 has no timeout, so a server that never
  answered hung requests and the failure policy never applied. Pass `None` for both for
  no timeout. With only `socket_timeout` given, redis-py chooses the connect timeout.
- `Rate` rejects NaN and infinite periods, and `str(rate)` no longer uses an exponent
  (`1/1e-05s`), which `Rate.parse` did not accept.
- A `cost` function that returns an int below 1 or above the smallest limit gets the
  client a `400` in the Starlette, FastAPI, Flask and Django integrations, not a `500`.
  Nothing is consumed, and shadow mode lets the request through.
- `SyncLimiter.close()` no longer leaves other threads blocked forever on calls in flight:
  they are cancelled and raise `RuntimeError`. New `timeout` argument (5 seconds by
  default), so that a stuck backend cannot block `close()` either.
- The `redis` extra requires redis-py 5.0.1 (`aclose()` is missing in 5.0.0) and the
  `opentelemetry` extra requires version 1.30 (the metrics hook failed on older ones).

## [0.1.2] - 2026-12-15

### Added

- `SyncLimiter` and `SyncReservation` (`throttlr.sync`): blocking `hit`, `enforce`,
  `peek`, `reset`, `reserve` and a decorator over any limiter, for Flask, Django,
  Celery and scripts. The memory backend runs in the calling thread; other backends run
  on one background event loop.
- Flask integration (`throttlr[flask]` extra): the `RateLimit` view decorator and the
  `RateLimitExtension` for a global limit.
- Django integration (`throttlr[django]` extra): the `rate_limit` view decorator, sync
  or async, and `RateLimitMiddleware`, configured through `settings.THROTTLR`.
- `Limiter.peek()` reports a limit without consuming it: whether a request of a given
  cost would pass, and the quota left right now. For `/quota` endpoints and usage pages.
- `Limiter.reset()` forgets what a key has consumed of the given rates (after a
  successful login, when an operator lifts a block). The deny-cache forgets them too.
- `Backend.peek()` and `Backend.reset()`, implemented by `MemoryBackend` and
  `RedisBackend`, and `throttlr.backends.base.peek_result()` for custom backends.
  **Custom backends must implement both methods** to satisfy the protocol.
- `by_network(ipv4_prefix=32, ipv6_prefix=64)` key function in the Starlette and FastAPI
  integrations, to key clients by the network their address belongs to.

### Fixed

- `by_ip` keys IPv6 clients by their `/64` network instead of the full address. One
  subscriber usually holds a whole `/64`, so it could switch addresses to get a fresh
  quota on every request. IPv4-mapped IPv6 addresses now count as the IPv4 address they
  carry. Stored state of IPv6 clients is keyed differently after the upgrade, so their
  counters start over once.
- `by_ip` logs a warning, once, when the server reports no client address: all such
  requests share the limit of the key `ip:unknown`.

### Documentation

- The site is built with Zensical, the successor of Material for MkDocs, which reaches
  end of life on 2027-05-05. Same `mkdocs.yml`, same look.

## [0.1.1] - 2026-12-14

### Added

- `Limiter.prefix` property, like the limiter's other settings. Use it to build a
  matching `RedisBackend(clear_pattern=...)`.

### Fixed

- `RedisBackend` raises `BackendError` for a malformed script reply instead of letting
  `struct.error` escape, so `on_backend_error` and the circuit breaker now apply to it.

### Documentation

- Where fixed and sliding windows start: at midnight UTC on Redis, at an arbitrary
  point with the memory backend.
- `clear_pattern` must match a limiter's non-default prefix.

## [0.1.0] - 2026-12-14

The first public release.

### Added

#### Core

- `Limiter` with `hit()`, `enforce()` and the `@limit` decorator. Several rates can be
  passed at once (`"10/second; 1000/day"`) and are checked atomically: either all of them
  are charged or none.
- Weighted requests via `cost=` (e.g. LLM tokens). A cost that could never pass is
  rejected with `ValueError` instead of being silently denied forever.
- `Rate` value object with a human-friendly parser (`"10/s"`, `"100 per 5 minutes"`)
  and compound definitions (`Rate.parse_many("10/s; 1000/day")`). Parsed rate strings
  are cached.
- `RateLimitResult`, modelled after the IETF RateLimit headers, with validated
  invariants. `RateLimitResult.rate` is the binding rate of a compound decision.
- `Clock` protocol with `MonotonicClock` and `ManualClock` for deterministic tests.
- Exception hierarchy rooted at `ThrottlrError`.

#### Algorithms

- `TokenBucket` (default), `GCRA`, `FixedWindow`, `SlidingWindow` (counter
  approximation) and `SlidingLog` (exact), as pure state transitions behind the
  `Algorithm` protocol. GCRA stores a single number per key and makes the same
  decisions as the token bucket.
- `Algorithm.adjust()` to correct an earlier charge; refunds go back into the window
  that was charged.

#### Backends

- `MemoryBackend`: thread- and asyncio-safe, with lazy and periodic expiry.
- `RedisBackend` (`throttlr[redis]` extra): one Lua script per algorithm evaluates all
  rates of a request and commits them all-or-nothing in a single round trip, using
  Redis server time counted from 2025-01-01 UTC. State and script arguments are packed
  doubles. Survives script cache flushes, works with `decode_responses=True`, and is
  loaded lazily so the core never imports `redis`. Tested against Redis 6.2, 7 and 8,
  and Valkey 8.
- Redis Cluster: `RedisBackend` accepts a `redis.asyncio.RedisCluster` client, and
  `RedisBackend.from_url(url, cluster=True)` creates one. Storage keys are
  `prefix:{key}:algorithm:rate`, so all rates of a call share a hash slot and stay
  atomic; keys starting with `}` are rejected.

#### Production features

- Reservations for costs known only after the work, such as LLM tokens:
  `async with limiter.reserve(key, rates, cost=estimate) as r: ... await r.commit(actual)`.
  The correction is atomic across all rates, extra cost is charged into debt, and
  `cancel()` refunds everything.
- Shadow mode: `Limiter(..., shadow=True)` runs the full algorithm and stores state as
  usual but never blocks. Results keep the would-be verdict in `allowed` and have
  `shadow=True`; each would-be denial is logged to the `throttlr.shadow` logger.
- Failure policy: `Limiter(..., on_backend_error="allow" | "deny" | "raise")` decides what
  happens when the backend fails (default `"raise"`). Results decided by the policy have
  `degraded=True`; absorbed failures are logged to the `throttlr.failure` logger.
- `CircuitBreaker`: after `failure_threshold` consecutive `BackendError`s it fails calls
  at once with `CircuitOpenError` and probes the backend after `recovery_timeout`.
- Deny-cache: `Limiter(..., deny_cache=DenyCache())` repeats denials locally, per rate,
  until their `retry_after`, so blocked clients cost no backend round trip.
- Hooks: `Limiter(..., hooks=[...])` calls each hook with a `LimitEvent` after every
  `hit`, `reserve` and reservation `commit`/`cancel`. A failing hook is logged to
  `throttlr.hooks` and skipped.

#### Integrations

- FastAPI: `Depends(RateLimit(limiter, "10/minute; 1000/day"))` with per-route counters
  keyed by path template, sync or async key and cost functions, and `429 Too Many
  Requests` on denial. The dependency returns the decision.
- `RateLimitMiddleware`: pure ASGI middleware for a global limit with exemptions; it
  does not overwrite headers set by a more specific route limit.
- Key functions `by_ip` and `by_header` (header values are hashed, so API keys never
  reach storage).
- `throttlr.headers.rate_limit_headers`: IETF `RateLimit` / `RateLimit-Policy` fields,
  legacy `X-RateLimit-*`, and `Retry-After`; durations are rounded up.
- Metrics: `PrometheusMetrics` (`throttlr[prometheus]` extra) and
  `OpenTelemetryMetrics` (`throttlr[opentelemetry]` extra) count decisions by limiter,
  operation, rates and outcome, and time the backend.

#### Project

- Documentation site with guides, design notes and an API reference generated from
  docstrings.
- Property-based tests for every algorithm, the deny-cache and reservations, and a
  parity test that checks the Redis scripts against the Python algorithms.
- Benchmarks against `limits` (`benchmarks/bench.py`, results in `docs/benchmarks.md`).
- A runnable FastAPI example app (`examples/fastapi_app.py`).

[Unreleased]: https://github.com/VictorNagibator/throttlr/compare/v0.1.3...HEAD
[0.1.3]: https://github.com/VictorNagibator/throttlr/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/VictorNagibator/throttlr/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/VictorNagibator/throttlr/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/VictorNagibator/throttlr/releases/tag/v0.1.0
