"""Prometheus metrics for limiters, as a hook.

Requires the ``prometheus`` extra (``pip install "throttlr[prometheus]"``).

Example:
    .. code-block:: python

        from throttlr import Limiter
        from throttlr.integrations.prometheus import PrometheusMetrics

        metrics = PrometheusMetrics()  # registers the metrics once
        api = Limiter(backend, hooks=[metrics.hook("api")])
        login = Limiter(backend, hooks=[metrics.hook("login")])

Two metrics are exported:

``throttlr_decisions_total`` (counter)
    One per operation. Labels: ``limiter`` (the hook's name), ``operation``
    (``hit``, ``reserve``, ``commit``), ``limit`` (the rates, e.g.
    ``10/s; 1000/d``), ``outcome`` (``allowed``, ``denied``, ``error``),
    ``shadow``, ``degraded`` and ``cached`` (``true`` or ``false``; ``cached``
    marks denials repeated by the deny-cache).

``throttlr_backend_duration_seconds`` (histogram)
    Time spent in the backend per operation, failed attempts included.
    Labels: ``limiter``, ``operation``. Operations that did not reach the
    backend (an open circuit, the deny-cache) are not observed.

The client key is never a label: it is unbounded, and every distinct value
would create a new time series. The ``limit`` label is bounded as long as the
rates come from configuration rather than from requests.
"""

from __future__ import annotations

from collections.abc import Sequence

from prometheus_client import REGISTRY, CollectorRegistry, Counter, Histogram

from throttlr.hooks import LimitEvent

__all__ = ["DEFAULT_BUCKETS", "PrometheusHook", "PrometheusMetrics"]

#: Histogram buckets in seconds: from an in-memory decision (microseconds) to
#: a Redis call that is about to time out.
DEFAULT_BUCKETS: tuple[float, ...] = (
    0.0001,
    0.00025,
    0.0005,
    0.001,
    0.0025,
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
)


class PrometheusMetrics:
    """The metrics of any number of limiters, registered once.

    Prometheus refuses to register a metric name twice in a registry, so the
    metrics live here and each limiter gets a lightweight :meth:`hook` that
    labels its events with the limiter's name.

    Args:
        registry: Where to register the metrics. Defaults to the global
            ``prometheus_client.REGISTRY``.
        namespace: Prefix of the metric names.
        buckets: Bucket boundaries of the duration histogram, in seconds.
    """

    def __init__(
        self,
        *,
        registry: CollectorRegistry | None = REGISTRY,
        namespace: str = "throttlr",
        buckets: Sequence[float] = DEFAULT_BUCKETS,
    ) -> None:
        self.decisions = Counter(
            "decisions",
            "Rate limit operations, by outcome.",
            ["limiter", "operation", "limit", "outcome", "shadow", "degraded", "cached"],
            namespace=namespace,
            registry=registry,
        )
        self.backend_duration = Histogram(
            "backend_duration_seconds",
            "Time spent in the rate limit backend per operation.",
            ["limiter", "operation"],
            namespace=namespace,
            registry=registry,
            buckets=tuple(buckets),
        )

    def hook(self, name: str = "default") -> PrometheusHook:
        """Return a hook that records events under ``limiter=name``."""
        return PrometheusHook(self, name)


class PrometheusHook:
    """Records :class:`~throttlr.LimitEvent` s into :class:`PrometheusMetrics`.

    Created by :meth:`PrometheusMetrics.hook`.
    """

    __slots__ = ("_metrics", "name")

    def __init__(self, metrics: PrometheusMetrics, name: str) -> None:
        self._metrics = metrics
        self.name = name

    def __call__(self, event: LimitEvent) -> None:
        """Record one event."""
        result = event.result
        self._metrics.decisions.labels(
            self.name,
            event.operation,
            event.limit,
            event.outcome,
            _flag(result is not None and result.shadow),
            _flag(result is not None and result.degraded),
            _flag(event.cached),
        ).inc()
        if event.duration > 0:
            self._metrics.backend_duration.labels(self.name, event.operation).observe(
                event.duration
            )

    def __repr__(self) -> str:
        return f"PrometheusHook(name={self.name!r})"


def _flag(value: bool) -> str:
    return "true" if value else "false"
