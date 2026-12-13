# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and the project adheres to [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- Redis Cluster: `RedisBackend` accepts a `redis.asyncio.RedisCluster` client, and
  `RedisBackend.from_url(url, cluster=True)` creates one. Compound limits stay atomic: the
  key is a hash tag, so all rates of a call share a slot.
- Deny-cache: `Limiter(..., deny_cache=DenyCache())` repeats denials locally, per rate,
  until their `retry_after`, so blocked clients cost no backend round trip. Refunds through
  the limiter clear the affected entries. Hooks get `LimitEvent.cached`, and the Prometheus
  and OpenTelemetry metrics a `cached` label.
- Hooks: `Limiter(..., hooks=[...])` calls each hook with a `LimitEvent` after every
  `hit`, `reserve` and reservation `commit`/`cancel` (operation, key, rates, cost, result,
  backend error, backend duration). A failing hook is logged to `throttlr.hooks` and skipped.
- Metrics: `throttlr.integrations.prometheus.PrometheusMetrics` (extra `prometheus`) and
  `throttlr.integrations.opentelemetry.OpenTelemetryMetrics` (extra `opentelemetry`) count
  decisions by limiter, operation, rates and outcome and time the backend.
- Documentation site (MkDocs Material, API reference generated from docstrings), built
  in strict mode on pull requests and deployed to GitHub Pages from `main`.
- Failure policy: `Limiter(..., on_backend_error="allow" | "deny" | "raise")` decides what
  happens when the backend fails (default `"raise"`). Results decided by the policy have
  `degraded=True`, `remaining=0`, and get no quota headers from the HTTP integrations.
  Absorbed failures are logged to the `throttlr.failure` logger.
- `CircuitBreaker`: after `failure_threshold` consecutive `BackendError`s it fails calls
  at once with `CircuitOpenError` and probes the backend after `recovery_timeout`. Every
  limiter has one; limiters can share one with `breaker=`.
- Benchmarks against `limits` (`benchmarks/bench.py`, results in `docs/benchmarks.md`).
- Shadow mode: `Limiter(..., shadow=True)` runs the full algorithm and stores state as
  usual but never blocks. Results keep the would-be verdict in `allowed` and have
  `shadow=True`; `enforce()`, `@limit`, `async with reserve(...)`, the FastAPI dependency
  and the middleware let every request through, without `429` or quota headers. Each
  would-be denial is logged to the `throttlr.shadow` logger at WARNING. `Limiter.shadow`
  tells which mode a limiter is in.
- Reservations for costs known only after the work, such as LLM tokens:
  `async with limiter.reserve(key, rates, cost=estimate) as r: ... await r.commit(actual)`.
  The correction is atomic across all rates, extra cost is charged into debt, refunds go
  back into the window that was charged, and `cancel()` refunds everything.
- `Algorithm.adjust()` and `Backend.adjust()`, implemented for all five algorithms in
  Python and Lua; the parity test now mixes refunds and extra charges into its traffic.
- The example app gains a `/v1/chat` endpoint that reserves `max_tokens` and commits
  the tokens actually used.
- `GCRA`, `SlidingWindow` (counter approximation) and `SlidingLog` (exact) algorithms,
  each with a Redis Lua script checked by the parity test. GCRA stores a single number
  per key and makes the same decisions as the token bucket, which a property test verifies.
- Property tests for every algorithm: window and sliding-interval bounds, the token
  bucket bound for GCRA, and `retry_after` honesty.

- FastAPI integration: `Depends(RateLimit(limiter, "10/minute; 1000/day"))` with
  per-route counters keyed by path template, sync or async key and cost functions,
  and `429 Too Many Requests` on denial. The dependency returns the decision.
- `RateLimitMiddleware`: pure ASGI middleware for a global limit with exemptions;
  does not overwrite headers set by a more specific route limit.
- Key functions `by_ip` and `by_header` (values are hashed, API keys never reach storage).
- `throttlr.headers.rate_limit_headers`: IETF `RateLimit` / `RateLimit-Policy` fields,
  legacy `X-RateLimit-*`, and `Retry-After`; durations are rounded up.
- `RateLimitResult.rate`: the binding rate of a decision.
- `starlette` extra (alias of `fastapi`) and a runnable example app.
- `RedisBackend` (`throttlr[redis]` extra): one Lua script per algorithm evaluates all
  rates of a request and commits them all-or-nothing in a single round-trip, using
  Redis server time. Survives script cache flushes, works with `decode_responses=True`,
  loaded lazily so the core never imports `redis`.
- Integration tests on real Redis via testcontainers, including a property-based
  parity test against the Python reference algorithms, and a CI compatibility matrix
  (Redis 6.2 / 7 / 8, Valkey 8).
- `Limiter` with `hit()`, `enforce()` and the `@limit` decorator. Several rates can be
  passed at once and are checked atomically: either all of them are charged or none.
- Weighted requests via `cost=` (e.g. LLM tokens); a cost that could never pass is
  rejected with `ValueError` instead of being silently denied forever.
- `FixedWindow` and `TokenBucket` algorithms as pure state transitions behind the
  `Algorithm` protocol.
- `MemoryBackend`: thread- and asyncio-safe, with lazy and periodic expiry.
- Storage keys use Redis Cluster hash tags (`prefix:{key}:algorithm:rate`) from day one.
- Property-based tests for algorithm upper bounds and `retry_after` honesty; doctests.
- `Rate` value object with a human-friendly parser (`"10/s"`, `"100 per 5 minutes"`)
  and compound definitions (`Rate.parse_many("10/s; 1000/day")`).
- `Clock` protocol with `MonotonicClock` and `ManualClock` for deterministic tests.
- `RateLimitResult` with validated invariants, modelled after the IETF RateLimit headers.
- Exception hierarchy rooted at `ThrottlrError`.
- Project tooling: uv, hatchling, ruff, mypy (strict), pytest + hypothesis, GitHub Actions.

### Changed

- Keys starting with `}` are rejected with `ValueError`: they would make an empty Redis
  Cluster hash tag and split the rates of one call over several slots.
- `RedisBackend` stores each state as packed little-endian doubles in a plain string
  key (one `GET`, one `SET ... PX`) instead of a hash, and exchanges script arguments and
  replies as packed doubles instead of text. Server time per decision is about 15% lower,
  60% lower for a full sliding log. Keys written by 0.0.1 are hashes and fail with
  `WRONGTYPE`: clear them with `RedisBackend.clear()` when upgrading.
- Rate strings are parsed once and cached, making a hit on the memory backend about 40%
  faster.
- `Backend.apply()` returns an `Outcome` with the results and the backend time of the
  evaluation, which reservations hand back to refund into the right window.
- `RedisBackend` counts server time from 2025-01-01 UTC instead of the Unix epoch,
  keeping about 30 times more sub-second precision in doubles.
