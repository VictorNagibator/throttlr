"""Hooks: LimitEvent reporting, and the Prometheus and OpenTelemetry hooks."""

import logging
from collections.abc import Sequence

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from prometheus_client import CollectorRegistry

from throttlr import (
    Algorithm,
    BackendError,
    CircuitBreaker,
    CircuitOpenError,
    Limiter,
    LimitEvent,
    ManualClock,
    MemoryBackend,
    Rate,
    RateLimitExceeded,
    RateLimitResult,
)
from throttlr.backends import Check, Outcome
from throttlr.integrations.opentelemetry import OpenTelemetryMetrics
from throttlr.integrations.prometheus import PrometheusMetrics


class FlakyBackend:
    """A memory backend that can be switched off."""

    def __init__(self, clock: ManualClock) -> None:
        self.clock = clock
        self.inner = MemoryBackend(clock=clock)
        self.down = False

    def _check(self) -> None:
        if self.down:
            raise BackendError("connection refused")

    async def apply(self, algorithm: Algorithm, checks: Sequence[Check], cost: int) -> Outcome:
        self._check()
        return await self.inner.apply(algorithm, checks, cost)

    async def adjust(
        self, algorithm: Algorithm, checks: Sequence[Check], delta: int, charged_at: float
    ) -> Outcome:
        self._check()
        return await self.inner.adjust(algorithm, checks, delta, charged_at)

    async def peek(self, algorithm: Algorithm, checks: Sequence[Check], cost: int) -> Outcome:
        self._check()
        return await self.inner.peek(algorithm, checks, cost)

    async def reset(self, keys: Sequence[str]) -> None:
        self._check()
        await self.inner.reset(keys)

    async def clear(self) -> None:
        await self.inner.clear()


class Recorder:
    def __init__(self) -> None:
        self.events: list[LimitEvent] = []

    def __call__(self, event: LimitEvent) -> None:
        self.events.append(event)

    @property
    def last(self) -> LimitEvent:
        return self.events[-1]


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def backend(clock: ManualClock) -> FlakyBackend:
    return FlakyBackend(clock)


@pytest.fixture
def recorder() -> Recorder:
    return Recorder()


def make(backend: FlakyBackend, recorder: Recorder, **kwargs: object) -> Limiter:
    breaker = CircuitBreaker(failure_threshold=2, recovery_timeout=10.0, clock=backend.clock)
    return Limiter(backend, breaker=breaker, hooks=[recorder], **kwargs)  # type: ignore[arg-type]


class TestLimitEvent:
    def test_limit_label_names_every_rate(self) -> None:
        event = LimitEvent(
            operation="hit", key="k", rates=(Rate(10, 1), Rate(1000, 86_400)), cost=1, result=None
        )
        assert event.limit == "10/s; 1000/d"

    @pytest.mark.parametrize(("allowed", "outcome"), [(True, "allowed"), (False, "denied")])
    def test_outcome(self, allowed: bool, outcome: str) -> None:
        result = RateLimitResult(
            allowed=allowed, limit=1, remaining=0, reset_after=1, retry_after=0 if allowed else 1
        )
        event = LimitEvent(operation="hit", key="k", rates=(Rate(1, 1),), cost=1, result=result)
        assert event.outcome == outcome

    def test_outcome_without_result_is_error(self) -> None:
        event = LimitEvent(operation="hit", key="k", rates=(Rate(1, 1),), cost=1, result=None)
        assert event.outcome == "error"


class TestLimiterEvents:
    def test_no_hooks_by_default(self) -> None:
        assert Limiter().hooks == ()

    async def test_hit(self, backend: FlakyBackend, recorder: Recorder) -> None:
        limiter = make(backend, recorder)
        result = await limiter.hit("user:42", "10/s; 1000/day", cost=3)
        event = recorder.last
        assert event.operation == "hit"
        assert event.key == "user:42"
        assert event.rates == Rate.parse_many("10/s; 1000/day")
        assert event.cost == 3
        assert event.result is result
        assert event.error is None
        assert event.duration >= 0

    async def test_one_event_per_call(self, backend: FlakyBackend, recorder: Recorder) -> None:
        limiter = make(backend, recorder)
        for _ in range(3):
            await limiter.hit("k", "2/minute")
        assert [e.outcome for e in recorder.events] == ["allowed", "allowed", "denied"]

    async def test_enforce_reports_before_raising(
        self, backend: FlakyBackend, recorder: Recorder
    ) -> None:
        limiter = make(backend, recorder)
        await limiter.enforce("k", "1/minute")
        with pytest.raises(RateLimitExceeded):
            await limiter.enforce("k", "1/minute")
        assert recorder.last.outcome == "denied"

    async def test_decorator(self, backend: FlakyBackend, recorder: Recorder) -> None:
        limiter = make(backend, recorder)

        @limiter.limit("5/minute", key="fixed")
        async def work() -> None: ...

        await work()
        assert recorder.last.key == "fixed"
        assert recorder.last.operation == "hit"

    async def test_shadow_reports_the_real_verdict(
        self, backend: FlakyBackend, recorder: Recorder
    ) -> None:
        limiter = make(backend, recorder, shadow=True)
        for _ in range(2):
            await limiter.enforce("k", "1/minute")
        event = recorder.last
        assert event.outcome == "denied"
        assert event.result is not None
        assert event.result.shadow

    async def test_failure_with_raise_policy(
        self, backend: FlakyBackend, recorder: Recorder
    ) -> None:
        limiter = make(backend, recorder)
        backend.down = True
        with pytest.raises(BackendError):
            await limiter.hit("k", "1/s")
        event = recorder.last
        assert event.result is None
        assert isinstance(event.error, BackendError)
        assert event.outcome == "error"

    @pytest.mark.parametrize(("policy", "outcome"), [("allow", "allowed"), ("deny", "denied")])
    async def test_failure_absorbed_by_policy(
        self, backend: FlakyBackend, recorder: Recorder, policy: str, outcome: str
    ) -> None:
        limiter = make(backend, recorder, on_backend_error=policy)
        backend.down = True
        await limiter.hit("k", "1/s")
        event = recorder.last
        assert event.outcome == outcome
        assert event.result is not None
        assert event.result.degraded
        assert isinstance(event.error, BackendError)

    async def test_open_circuit_has_no_duration(
        self, backend: FlakyBackend, recorder: Recorder
    ) -> None:
        limiter = make(backend, recorder, on_backend_error="allow")
        backend.down = True
        for _ in range(3):
            await limiter.hit("k", "1/s")
        event = recorder.last
        assert isinstance(event.error, CircuitOpenError)
        assert event.duration == 0.0

    async def test_invalid_arguments_report_nothing(
        self, backend: FlakyBackend, recorder: Recorder
    ) -> None:
        limiter = make(backend, recorder)
        with pytest.raises(ValueError, match="exceeds"):
            await limiter.hit("k", "1/s", cost=2)
        assert recorder.events == []


class TestReservationEvents:
    async def test_reserve_and_commit(self, backend: FlakyBackend, recorder: Recorder) -> None:
        limiter = make(backend, recorder)
        async with limiter.reserve("team:7", "1000/minute", cost=400) as reservation:
            quota = await reservation.commit(150)
        reserve, commit = recorder.events
        assert (reserve.operation, reserve.cost, reserve.key) == ("reserve", 400, "team:7")
        assert (commit.operation, commit.cost, commit.key) == ("commit", 150, "team:7")
        assert commit.result is quota
        assert commit.rates == (Rate(1000, 60),)

    async def test_cancel_is_a_commit_of_zero(
        self, backend: FlakyBackend, recorder: Recorder
    ) -> None:
        limiter = make(backend, recorder)
        reservation = await limiter.reserve("k", "10/minute", cost=5)
        await reservation.cancel()
        assert (recorder.last.operation, recorder.last.cost) == ("commit", 0)

    async def test_failed_commit(self, backend: FlakyBackend, recorder: Recorder) -> None:
        limiter = make(backend, recorder)
        reservation = await limiter.reserve("k", "10/minute", cost=5)
        backend.down = True
        with pytest.raises(BackendError):
            await reservation.commit(3)
        assert recorder.last.operation == "commit"
        assert recorder.last.outcome == "error"

    async def test_commit_with_nothing_to_correct(
        self, backend: FlakyBackend, recorder: Recorder
    ) -> None:
        limiter = make(backend, recorder, on_backend_error="allow")
        backend.down = True
        reservation = await limiter.reserve("k", "10/minute", cost=5)
        await reservation.commit(3)
        event = recorder.last
        assert event.operation == "commit"
        assert event.duration == 0.0
        assert event.result is reservation.result

    async def test_shadow_denied_commit(self, backend: FlakyBackend, recorder: Recorder) -> None:
        limiter = make(backend, recorder, shadow=True)
        await limiter.hit("k", "5/minute", cost=5)
        async with limiter.reserve("k", "5/minute", cost=5) as reservation:
            await reservation.commit(5)
        assert recorder.last.operation == "commit"
        assert recorder.last.outcome == "denied"
        assert recorder.last.duration == 0.0


class TestFailingHooks:
    async def test_exception_is_logged_and_ignored(
        self, recorder: Recorder, caplog: pytest.LogCaptureFixture
    ) -> None:
        def broken(event: LimitEvent) -> None:
            raise RuntimeError("metrics are down")

        limiter = Limiter(hooks=[broken, recorder])
        with caplog.at_level(logging.ERROR, logger="throttlr.hooks"):
            result = await limiter.hit("k", "1/s")
        assert result.allowed
        assert len(recorder.events) == 1  # the next hook still ran
        assert "metrics are down" in caplog.text


class TestPrometheus:
    async def test_counts_and_durations(self, backend: FlakyBackend) -> None:
        registry = CollectorRegistry()
        metrics = PrometheusMetrics(registry=registry)
        limiter = Limiter(backend, hooks=[metrics.hook("api")])
        for _ in range(3):
            await limiter.hit("k", "2/minute")

        def decisions(outcome: str) -> float | None:
            return registry.get_sample_value(
                "throttlr_decisions_total",
                {
                    "limiter": "api",
                    "operation": "hit",
                    "limit": "2/m",
                    "outcome": outcome,
                    "shadow": "false",
                    "degraded": "false",
                    "cached": "false",
                },
            )

        assert decisions("allowed") == 2
        assert decisions("denied") == 1
        count = registry.get_sample_value(
            "throttlr_backend_duration_seconds_count", {"limiter": "api", "operation": "hit"}
        )
        assert count == 3

    async def test_several_limiters_share_the_metrics(self, backend: FlakyBackend) -> None:
        registry = CollectorRegistry()
        metrics = PrometheusMetrics(registry=registry)
        api = Limiter(backend, hooks=[metrics.hook("api")])
        login = Limiter(backend, hooks=[metrics.hook("login")], prefix="login")
        await api.hit("k", "5/s")
        await login.hit("k", "5/s")
        for name in ("api", "login"):
            labels = {"limiter": name, "operation": "hit"}
            assert registry.get_sample_value("throttlr_backend_duration_seconds_count", labels) == 1

    async def test_degraded_and_error(self, backend: FlakyBackend) -> None:
        registry = CollectorRegistry()
        metrics = PrometheusMetrics(registry=registry)
        limiter = Limiter(backend, on_backend_error="deny", hooks=[metrics.hook()])
        backend.down = True
        await limiter.hit("k", "5/s")
        labels = {
            "limiter": "default",
            "operation": "hit",
            "limit": "5/s",
            "outcome": "denied",
            "shadow": "false",
            "degraded": "true",
            "cached": "false",
        }
        assert registry.get_sample_value("throttlr_decisions_total", labels) == 1

    def test_repr(self) -> None:
        hook = PrometheusMetrics(registry=CollectorRegistry()).hook("api")
        assert repr(hook) == "PrometheusHook(name='api')"


class TestOpenTelemetry:
    async def test_counts_and_durations(self, backend: FlakyBackend) -> None:
        reader = InMemoryMetricReader()
        provider = MeterProvider(metric_readers=[reader])
        metrics = OpenTelemetryMetrics(meter_provider=provider)
        limiter = Limiter(backend, on_backend_error="allow", hooks=[metrics.hook("api")])
        for _ in range(3):
            await limiter.hit("k", "2/minute")
        backend.down = True
        await limiter.hit("k", "2/minute")

        data = reader.get_metrics_data()
        assert data is not None
        found = {
            m.name: m.data.data_points
            for rm in data.resource_metrics
            for sm in rm.scope_metrics
            for m in sm.metrics
        }
        counts = {
            (p.attributes["throttlr.outcome"], p.attributes["throttlr.degraded"]): p.value  # type: ignore[index, union-attr]
            for p in found["throttlr.decisions"]
        }
        assert counts == {("allowed", False): 2, ("denied", False): 1, ("allowed", True): 1}
        errors = [
            p
            for p in found["throttlr.decisions"]
            if p.attributes is not None and "error.type" in p.attributes
        ]
        assert errors[0].attributes["error.type"] == "BackendError"  # type: ignore[index]
        durations = sum(p.count for p in found["throttlr.backend.duration"])  # type: ignore[union-attr, misc]
        assert durations == 4

    def test_repr(self) -> None:
        hook = OpenTelemetryMetrics(meter_provider=MeterProvider()).hook("api")
        assert repr(hook) == "OpenTelemetryHook(name='api')"
