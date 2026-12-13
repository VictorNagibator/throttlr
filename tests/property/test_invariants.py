"""Property-based tests: guarantees that must hold for *any* traffic pattern.

Hypothesis generates random sequences of (time step, cost) pairs, runs them
through a real Limiter with a ManualClock, and checks each algorithm's
mathematical upper bound on admitted cost. When a property fails, Hypothesis
shrinks the input to a minimal counterexample.
"""

import asyncio
import math

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from throttlr import (
    GCRA,
    Algorithm,
    DenyCache,
    FixedWindow,
    Limiter,
    ManualClock,
    MemoryBackend,
    Rate,
    SlidingLog,
    SlidingWindow,
    TokenBucket,
)

LIMIT, PERIOD = 5, 10.0
RATE = Rate(LIMIT, PERIOD)

# Random traffic: gaps between requests from 0 (simultaneous) to 1.5 periods.
traffic = st.lists(
    st.tuples(
        st.floats(min_value=0, max_value=PERIOD * 1.5, allow_nan=False),
        st.integers(min_value=1, max_value=LIMIT),
    ),
    max_size=60,
)


Steps = list[tuple[float, int]]


def admitted(limiter: Limiter, clock: ManualClock, steps: Steps) -> Steps:
    """Replay traffic and return (time, cost) of every admitted request."""

    async def replay() -> Steps:
        accepted = []
        for gap, cost in steps:
            clock.advance(gap)
            if (await limiter.hit("k", RATE, cost=cost)).allowed:
                accepted.append((clock.now(), cost))
        return accepted

    return asyncio.run(replay())


@pytest.mark.parametrize("algorithm", [FixedWindow(), SlidingWindow()], ids=lambda a: a.name)
@settings(max_examples=300)
@given(steps=traffic)
def test_windowed_never_exceed_limit_per_window(algorithm: Algorithm, steps: Steps) -> None:
    # The sliding estimate is never below the current window's counter, so a
    # sliding window is at least as strict as a fixed one on aligned windows.
    clock = ManualClock()
    accepted = admitted(Limiter(MemoryBackend(clock=clock), algorithm), clock, steps)

    per_window: dict[int, int] = {}
    for at, cost in accepted:
        window = math.floor(at / PERIOD)
        per_window[window] = per_window.get(window, 0) + cost
    assert all(total <= LIMIT for total in per_window.values())


@settings(max_examples=300)
@given(traffic)
def test_sliding_window_bounds_any_interval(steps: Steps) -> None:
    # The approximation's worst case: any interval of one period (not just
    # aligned windows) sees at most twice the limit. In exact arithmetic it is
    # strictly less; the EPSILON tolerance makes "at most" the honest claim.
    clock = ManualClock()
    accepted = admitted(Limiter(MemoryBackend(clock=clock), SlidingWindow()), clock, steps)

    for i, (start, _) in enumerate(accepted):
        total = sum(cost for at, cost in accepted[i:] if at < start + PERIOD)
        assert total <= 2 * LIMIT


@settings(max_examples=300)
@given(traffic)
def test_sliding_log_is_exact_over_any_interval(steps: Steps) -> None:
    # The sliding log's promise: no interval of one period (minus the float
    # tolerance) ever sees more than the limit.
    clock = ManualClock()
    accepted = admitted(Limiter(MemoryBackend(clock=clock), SlidingLog()), clock, steps)

    for i, (start, _) in enumerate(accepted):
        total = sum(cost for at, cost in accepted[i:] if at - start < PERIOD - 1e-6)
        assert total <= LIMIT


@pytest.mark.parametrize("algorithm", [TokenBucket(), GCRA()], ids=lambda a: a.name)
@settings(max_examples=300)
@given(steps=traffic)
def test_burst_plus_refill_bound(algorithm: Algorithm, steps: Steps) -> None:
    # Over any interval [t1, t2] a token bucket (and GCRA, its single-number
    # equivalent) admits at most capacity + (t2 - t1) * refill_rate.
    clock = ManualClock()
    accepted = admitted(Limiter(MemoryBackend(clock=clock), algorithm), clock, steps)

    for i, (start, _) in enumerate(accepted):
        total = 0
        for end, cost in accepted[i:]:
            total += cost
            assert total <= LIMIT + (end - start) * LIMIT / PERIOD + 1e-6


# Gaps that are multiples of 1/64 s: exactly representable, so two algorithms
# that are equal in exact arithmetic cannot drift apart through rounding.
dyadic_traffic = st.lists(
    st.tuples(
        st.integers(min_value=0, max_value=int(PERIOD * 1.5 * 64)).map(lambda n: n / 64),
        st.integers(min_value=1, max_value=LIMIT),
    ),
    max_size=60,
)


@settings(max_examples=300)
@given(dyadic_traffic)
def test_gcra_is_equivalent_to_token_bucket(steps: Steps) -> None:
    clock_a, clock_b = ManualClock(), ManualClock()
    gcra = Limiter(MemoryBackend(clock=clock_a), GCRA())
    bucket = Limiter(MemoryBackend(clock=clock_b), TokenBucket())

    async def scenario() -> None:
        for gap, cost in steps:
            clock_a.advance(gap)
            clock_b.advance(gap)
            a = await gcra.hit("k", RATE, cost=cost)
            b = await bucket.hit("k", RATE, cost=cost)
            assert (a.allowed, a.remaining) == (b.allowed, b.remaining)
            assert a.retry_after == pytest.approx(b.retry_after, abs=1e-9)
            assert a.reset_after == pytest.approx(b.reset_after, abs=1e-9)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "algorithm",
    [
        FixedWindow(),
        SlidingWindow(),
        SlidingLog(),
        TokenBucket(),
        GCRA(),
    ],
    ids=lambda a: a.name,
)
@settings(max_examples=200)
@given(steps=traffic)
def test_retry_after_is_honest(algorithm: Algorithm, steps: Steps) -> None:
    # Waiting exactly retry_after must be enough for the same request to pass.
    clock = ManualClock()
    limiter = Limiter(MemoryBackend(clock=clock), algorithm)

    async def scenario() -> None:
        for gap, cost in steps:
            clock.advance(gap)
            result = await limiter.hit("k", RATE, cost=cost)
            if not result.allowed:
                clock.advance(result.retry_after)
                assert (await limiter.hit("k", RATE, cost=cost)).allowed

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "algorithm",
    [FixedWindow(), SlidingWindow(), SlidingLog(), TokenBucket(), GCRA()],
    ids=lambda a: a.name,
)
@settings(max_examples=200)
@given(steps=traffic, smaller=st.integers(min_value=0, max_value=LIMIT - 1))
def test_retry_after_is_tight(algorithm: Algorithm, steps: Steps, smaller: int) -> None:
    # The converse, which the deny-cache relies on: a request of the same cost
    # or more is still denied until retry_after has passed, if nothing is
    # refunded in between (other traffic only consumes more).
    clock = ManualClock()
    limiter = Limiter(MemoryBackend(clock=clock), algorithm)

    async def scenario() -> None:
        for gap, cost in steps:
            clock.advance(gap)
            result = await limiter.hit("k", RATE, cost=cost)
            if not result.allowed and result.retry_after > 1e-3:
                clock.advance(result.retry_after - 1e-3)
                bigger = min(LIMIT, cost + smaller)
                assert not (await limiter.hit("k", RATE, cost=bigger)).allowed
                assert not (await limiter.hit("k", RATE, cost=cost)).allowed

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "algorithm",
    [FixedWindow(), SlidingWindow(), SlidingLog(), TokenBucket(), GCRA()],
    ids=lambda a: a.name,
)
@settings(max_examples=200)
@given(steps=traffic)
def test_deny_cache_changes_no_decision(algorithm: Algorithm, steps: Steps) -> None:
    # Without refunds, a limiter with a deny-cache admits exactly the same
    # requests as one without; it only asks the backend less often.
    clock = ManualClock()
    plain = Limiter(MemoryBackend(clock=clock), algorithm)
    cached = Limiter(MemoryBackend(clock=clock), algorithm, deny_cache=DenyCache(clock=clock))

    async def scenario() -> None:
        for gap, cost in steps:
            clock.advance(gap)
            expected = await plain.hit("k", RATE, cost=cost)
            actual = await cached.hit("k", RATE, cost=cost)
            assert actual.allowed == expected.allowed
            if actual.allowed:
                assert actual == expected

    asyncio.run(scenario())


# Reservations: (gap, estimate, actual, commit the oldest open reservation now?).
# Actual costs never exceed the estimate here: an extra charge is debt the
# caller is allowed to run up, so it is outside the bounds below by design.
reservation_traffic = st.lists(
    st.tuples(
        st.floats(min_value=0, max_value=PERIOD * 1.5, allow_nan=False),
        st.integers(min_value=1, max_value=LIMIT),
        st.integers(min_value=0, max_value=LIMIT),
        st.booleans(),
    ),
    max_size=40,
)


Events = list[tuple[float, int]]


def consumed_with_reservations(
    algorithm: Algorithm, steps: list[tuple[float, int, int, bool]]
) -> tuple[Events, Events]:
    """Replay reservations.

    Returns (reserve time, actual cost) of the admitted reservations and
    (commit time, refunded amount) of the commits.
    """
    clock = ManualClock()
    limiter = Limiter(MemoryBackend(clock=clock), algorithm)

    async def replay() -> tuple[Events, Events]:
        consumed: Events = []
        refunds: Events = []
        open_reservations = []
        for gap, estimate, actual, commit_now in steps:
            clock.advance(gap)
            reservation = await limiter.reserve("k", RATE, cost=estimate)
            if reservation.allowed:
                real = min(actual, estimate)
                open_reservations.append((reservation, real))
                consumed.append((clock.now(), real))
            # Commits arrive late and out of step with new reservations.
            if commit_now and open_reservations:
                oldest, real = open_reservations.pop(0)
                await oldest.commit(real)
                refunds.append((clock.now(), oldest.estimate - real))
        return consumed, refunds

    return asyncio.run(replay())


@pytest.mark.parametrize("algorithm", [TokenBucket(), GCRA()], ids=lambda a: a.name)
@settings(max_examples=300)
@given(steps=reservation_traffic)
def test_refunds_are_bounded_for_buckets(
    algorithm: Algorithm, steps: list[tuple[float, int, int, bool]]
) -> None:
    # A bucket never holds more than its capacity, and in [s, e] it only gains
    # the refill plus the refunds committed in [s, e]. So real consumption is
    # bounded by the plain-hit bound plus those refunds: a late refund can
    # raise a burst by at most its own amount, and never the sustained rate.
    # (Exactness would need the bucket's level history; see docs/design.md D4.)
    consumed, refunds = consumed_with_reservations(algorithm, steps)
    for i, (start, _) in enumerate(consumed):
        total = 0
        for end, cost in consumed[i:]:
            total += cost
            refunded = sum(amount for at, amount in refunds if start <= at <= end)
            assert total <= LIMIT + (end - start) * LIMIT / PERIOD + refunded + 1e-6


@pytest.mark.parametrize("algorithm", [FixedWindow(), SlidingWindow()], ids=lambda a: a.name)
@settings(max_examples=300)
@given(steps=reservation_traffic)
def test_refunds_never_create_quota_for_windows(
    algorithm: Algorithm, steps: list[tuple[float, int, int, bool]]
) -> None:
    # Exact: a refund only goes back into the window it was charged to, so
    # the counters end up as if the actual cost had been charged.
    consumed, _ = consumed_with_reservations(algorithm, steps)
    per_window: dict[int, int] = {}
    for at, cost in consumed:
        window = math.floor(at / PERIOD)
        per_window[window] = per_window.get(window, 0) + cost
    assert all(total <= LIMIT for total in per_window.values())


@settings(max_examples=300)
@given(steps=reservation_traffic)
def test_refunds_never_create_quota_for_sliding_logs(
    steps: list[tuple[float, int, int, bool]],
) -> None:
    # Exact: a refund comes off the entry that was charged.
    consumed, _ = consumed_with_reservations(SlidingLog(), steps)
    for i, (start, _) in enumerate(consumed):
        total = sum(cost for at, cost in consumed[i:] if at - start < PERIOD - 1e-6)
        assert total <= LIMIT
