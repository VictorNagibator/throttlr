# Metrics and hooks

A limit you cannot see is a limit you cannot tune. Every limiter reports each
decision to its **hooks**: plain callables that receive a
[`LimitEvent`][throttlr.LimitEvent]. throttlr ships hooks for Prometheus and
OpenTelemetry, and anything else is a function away.

## Prometheus

`pip install "throttlr[prometheus]"`

```python
from throttlr import Limiter
from throttlr.backends import RedisBackend
from throttlr.integrations.prometheus import PrometheusMetrics

backend = RedisBackend.from_url("redis://localhost:6379/0")
metrics = PrometheusMetrics()  # registers the metrics in the default registry, once

api = Limiter(backend, hooks=[metrics.hook("api")])
login = Limiter(backend, hooks=[metrics.hook("login")], on_backend_error="deny")
```

Expose them as you already do, for example with
`prometheus_client.make_asgi_app()`. Two metrics are exported:

| Metric | Type | Labels |
|---|---|---|
| `throttlr_decisions_total` | counter | `limiter`, `operation`, `limit`, `outcome`, `shadow`, `degraded`, `cached` |
| `throttlr_backend_duration_seconds` | histogram | `limiter`, `operation` |

- `limiter` is the name given to `metrics.hook(...)`.
- `operation` is `hit` (also `enforce`, the decorator and the HTTP
  integrations), `reserve` or `commit` (also `cancel`).
- `limit` names the rates, such as `10/s; 1000/d`.
- `outcome` is `allowed`, `denied` or `error` (the backend failed and the
  failure policy is `"raise"`).
- `shadow`, `degraded` and `cached` are `true` or `false`; see
  [shadow mode](shadow-mode.md), [backend failures](failures.md) and the
  [deny-cache](deny-cache.md).

Some queries:

```promql
# Share of requests denied, per limiter and limit
sum by (limiter, limit) (rate(throttlr_decisions_total{operation="hit", outcome="denied"}[5m]))
  / sum by (limiter, limit) (rate(throttlr_decisions_total{operation="hit"}[5m]))

# What a shadow limit would deny
sum by (limit) (rate(throttlr_decisions_total{shadow="true", outcome="denied"}[5m]))

# Requests decided by the failure policy: Redis is down
sum by (limiter) (rate(throttlr_decisions_total{degraded="true"}[1m]))

# Share of denials answered by the deny-cache
sum(rate(throttlr_decisions_total{outcome="denied", cached="true"}[5m]))
  / sum(rate(throttlr_decisions_total{outcome="denied"}[5m]))

# p99 time spent in the backend
histogram_quantile(0.99, sum by (le, limiter) (rate(throttlr_backend_duration_seconds_bucket[5m])))
```

## OpenTelemetry

`pip install "throttlr[opentelemetry]"` installs only the OpenTelemetry API.
Configure the SDK and an exporter as usual; without them the instruments
record nothing.

```python
from throttlr import Limiter
from throttlr.integrations.opentelemetry import OpenTelemetryMetrics

metrics = OpenTelemetryMetrics()  # meter "throttlr" from the global MeterProvider
limiter = Limiter(hooks=[metrics.hook("api")])
```

It records the counter `throttlr.decisions` and the histogram
`throttlr.backend.duration` (in seconds), with the same information as
attributes: `throttlr.limiter`, `throttlr.operation`, `throttlr.limit`,
`throttlr.outcome`, `throttlr.shadow`, `throttlr.degraded` and
`throttlr.cached`, plus
`error.type` when the backend failed.

## Your own hook

A hook is any callable that takes a `LimitEvent`:

```python
import logging

from throttlr import Limiter, LimitEvent

log = logging.getLogger("audit")


def log_denials(event: LimitEvent) -> None:
    if event.outcome == "denied" and event.result is not None:
        log.info(
            "denied %s on %s, retry in %.1fs", event.key, event.limit, event.result.retry_after
        )


limiter = Limiter(hooks=[log_denials])
```

An event carries:

| Field | Meaning |
|---|---|
| `operation` | `"hit"`, `"reserve"` or `"commit"` |
| `key` | the caller's key, such as `user:42` |
| `rates`, `limit` | the rates, as `Rate` objects and as a label |
| `cost` | the cost; the estimate for `reserve`, the actual cost for `commit` |
| `result` | the [`RateLimitResult`][throttlr.RateLimitResult], or `None` if the operation failed without a decision |
| `outcome` | `"allowed"`, `"denied"` or `"error"` |
| `error` | the `BackendError`, if the backend failed (also when the failure policy decided) |
| `duration` | seconds spent in the backend; `0.0` if it was not called |
| `cached` | whether the [deny-cache](deny-cache.md) answered instead of the backend |

!!! warning "Keep hooks cheap, and keys out of labels"
    Hooks run inline, on the request path: increment a counter, record a
    value, and hand anything slow to a queue. A hook that raises is logged to
    the `throttlr.hooks` logger and skipped; it never breaks the limit.

    `event.key` identifies a client, so it is unbounded. As a metric label it
    would create one time series per client. `event.limit` is bounded as
    long as the rates come from your configuration.
