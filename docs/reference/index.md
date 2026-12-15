# API reference

Everything listed here is public and imported from `throttlr` itself, except
for the backends (`throttlr.backends`), the HTTP integrations
(`throttlr.integrations.*`) and the header helpers (`throttlr.headers`).
Anything else is an implementation detail and may change without notice.

| Page | Contents |
|---|---|
| [Limiter](limiter.md) | `Limiter`, `Reservation`, `SyncLimiter`, `SyncReservation`, `RateSpec`, `FailurePolicy` |
| [Rates and results](rates.md) | `Rate`, `RateLimitResult` |
| [Algorithms](algorithms.md) | the five algorithms and the `Algorithm` protocol |
| [Backends](backends.md) | `MemoryBackend`, `RedisBackend` and the `Backend` protocol |
| [Circuit breaker](breaker.md) | `CircuitBreaker`, `BreakerState` |
| [Deny-cache](deny-cache.md) | `DenyCache` |
| [Hooks](hooks.md) | `LimitEvent`, `Hook`, the Prometheus and OpenTelemetry hooks |
| [Clocks](clocks.md) | `Clock`, `MonotonicClock`, `ManualClock` |
| [Exceptions](exceptions.md) | the exception hierarchy |
| [HTTP integrations](integrations.md) | FastAPI, ASGI, Flask and Django integrations, key functions, headers |
