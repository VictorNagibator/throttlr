"""OpenTelemetry metrics for limiters, as a hook.

Requires the ``opentelemetry`` extra (``pip install "throttlr[opentelemetry]"``),
which installs only the OpenTelemetry API. Configure a ``MeterProvider`` with
the SDK and an exporter as usual; without one, the instruments do nothing.

Example:
    .. code-block:: python

        from throttlr import Limiter
        from throttlr.integrations.opentelemetry import OpenTelemetryMetrics

        metrics = OpenTelemetryMetrics()  # uses the global MeterProvider
        api = Limiter(backend, hooks=[metrics.hook("api")])

Two instruments are recorded, under the meter ``throttlr``:

``throttlr.decisions`` (counter, ``{decision}``)
    One per operation. Attributes: ``throttlr.limiter`` (the hook's name),
    ``throttlr.operation`` (``hit``, ``reserve``, ``commit``),
    ``throttlr.limit`` (the rates, e.g. ``10/s; 1000/d``),
    ``throttlr.outcome`` (``allowed``, ``denied``, ``error``),
    ``throttlr.shadow``, ``throttlr.degraded`` and ``throttlr.cached``
    (booleans; ``throttlr.cached`` marks denials repeated by the deny-cache), and
    ``error.type`` (the exception class) when the backend failed.

``throttlr.backend.duration`` (histogram, ``s``)
    Time spent in the backend per operation, failed attempts included.
    Attributes: ``throttlr.limiter``, ``throttlr.operation``, and
    ``error.type`` when the backend failed. Operations that did not reach the
    backend (an open circuit, the deny-cache) are not recorded.

The client key is never an attribute: it is unbounded, and every distinct
value would create a new time series.
"""

from __future__ import annotations

from opentelemetry import metrics
from opentelemetry.util.types import AttributeValue

from throttlr import __version__
from throttlr.hooks import LimitEvent

__all__ = ["OpenTelemetryHook", "OpenTelemetryMetrics"]

#: Advisory histogram boundaries in seconds; an SDK view can override them.
_BUCKETS = [0.0001, 0.00025, 0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0]


class OpenTelemetryMetrics:
    """The instruments of any number of limiters.

    Args:
        meter_provider: Where to create the meter. Defaults to the global
            provider (``opentelemetry.metrics.set_meter_provider``).
    """

    def __init__(self, *, meter_provider: metrics.MeterProvider | None = None) -> None:
        meter = metrics.get_meter("throttlr", __version__, meter_provider)
        self.decisions = meter.create_counter(
            "throttlr.decisions",
            unit="{decision}",
            description="Rate limit operations, by outcome.",
        )
        self.backend_duration = meter.create_histogram(
            "throttlr.backend.duration",
            unit="s",
            description="Time spent in the rate limit backend per operation.",
            explicit_bucket_boundaries_advisory=_BUCKETS,
        )

    def hook(self, name: str = "default") -> OpenTelemetryHook:
        """Return a hook that records events with ``throttlr.limiter=name``."""
        return OpenTelemetryHook(self, name)


class OpenTelemetryHook:
    """Records :class:`~throttlr.LimitEvent` s with :class:`OpenTelemetryMetrics`.

    Created by :meth:`OpenTelemetryMetrics.hook`.
    """

    __slots__ = ("_metrics", "name")

    def __init__(self, metrics: OpenTelemetryMetrics, name: str) -> None:
        self._metrics = metrics
        self.name = name

    def __call__(self, event: LimitEvent) -> None:
        """Record one event."""
        result = event.result
        base: dict[str, AttributeValue] = {
            "throttlr.limiter": self.name,
            "throttlr.operation": event.operation,
        }
        if event.error is not None:
            base["error.type"] = type(event.error).__qualname__
        self._metrics.decisions.add(
            1,
            {
                **base,
                "throttlr.limit": event.limit,
                "throttlr.outcome": event.outcome,
                "throttlr.shadow": result is not None and result.shadow,
                "throttlr.degraded": result is not None and result.degraded,
                "throttlr.cached": event.cached,
            },
        )
        if event.duration > 0:
            self._metrics.backend_duration.record(event.duration, base)

    def __repr__(self) -> str:
        return f"OpenTelemetryHook(name={self.name!r})"
