"""Reservations: charge an estimate, then commit the real cost."""

import asyncio
from collections.abc import Sequence

import pytest

from throttlr import (
    Algorithm,
    BackendError,
    FixedWindow,
    Limiter,
    ManualClock,
    MemoryBackend,
    RateLimitExceeded,
    RateLimitResult,
    Reservation,
)
from throttlr.backends import Check, Outcome

TOKENS = "100/minute"


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def limiter(clock: ManualClock) -> Limiter:
    return Limiter(MemoryBackend(clock=clock))


async def test_estimate_is_charged_up_front(limiter: Limiter) -> None:
    reservation = await limiter.reserve("team", TOKENS, cost=40)
    assert isinstance(reservation, Reservation)
    assert reservation.allowed
    assert reservation.estimate == 40
    assert reservation.result.remaining == 60
    # Concurrent requests see the estimate immediately.
    assert (await limiter.hit("team", TOKENS)).remaining == 59


async def test_commit_refunds_an_overestimate(limiter: Limiter) -> None:
    reservation = await limiter.reserve("team", TOKENS, cost=40)
    result = await reservation.commit(10)
    assert result.allowed
    assert result.remaining == 90
    assert reservation.settled
    assert (await limiter.hit("team", TOKENS)).remaining == 89


async def test_commit_charges_an_underestimate_even_into_debt(limiter: Limiter) -> None:
    reservation = await limiter.reserve("team", TOKENS, cost=90)
    result = await reservation.commit(150)
    assert result.allowed  # the work is done: the charge cannot be refused
    assert result.remaining == 0

    denied = await limiter.hit("team", TOKENS)
    assert not denied.allowed
    # 50 tokens of debt + 1 for the request, at 0.6 s per token.
    assert denied.retry_after == pytest.approx(30.6)


async def test_cancel_refunds_everything(limiter: Limiter) -> None:
    reservation = await limiter.reserve("team", TOKENS, cost=100)
    result = await reservation.cancel()
    assert result.remaining == 100


async def test_compound_rates_are_corrected_together(limiter: Limiter) -> None:
    reservation = await limiter.reserve("team", "10/second; 100/minute", cost=8)
    await reservation.commit(2)
    # Both rates got 6 back: 8 of "10/second" are available again.
    assert (await limiter.hit("team", "10/second; 100/minute", cost=8)).allowed


async def test_settles_only_once(limiter: Limiter) -> None:
    reservation = await limiter.reserve("team", TOKENS, cost=10)
    await reservation.commit(5)
    with pytest.raises(RuntimeError, match="already settled"):
        await reservation.commit(5)
    with pytest.raises(RuntimeError, match="already settled"):
        await reservation.cancel()


async def test_denied_reservation_charges_nothing(limiter: Limiter) -> None:
    await limiter.hit("team", TOKENS, cost=95)
    reservation = await limiter.reserve("team", TOKENS, cost=10)
    assert not reservation.allowed
    assert reservation.settled
    with pytest.raises(RuntimeError, match="denied"):
        await reservation.commit(3)
    assert (await limiter.hit("team", TOKENS, cost=5)).allowed


@pytest.mark.parametrize(
    ("actual", "error"), [(-1, ValueError), (1.5, TypeError), (True, TypeError)]
)
async def test_rejects_invalid_actual_cost(
    limiter: Limiter, actual: object, error: type[Exception]
) -> None:
    reservation = await limiter.reserve("team", TOKENS, cost=10)
    with pytest.raises(error):
        await reservation.commit(actual)  # type: ignore[arg-type]
    assert not reservation.settled


def test_validates_arguments_without_awaiting(limiter: Limiter) -> None:
    # Errors surface at the call, not when (or if) the result is awaited.
    with pytest.raises(ValueError, match="exceeds the smallest limit"):
        limiter.reserve("team", TOKENS, cost=101)
    with pytest.raises(ValueError, match="key"):
        limiter.reserve("", TOKENS, cost=1)


async def test_context_manager_runs_the_body_with_the_estimate_charged(
    limiter: Limiter,
) -> None:
    async with limiter.reserve("team", TOKENS, cost=30) as reservation:
        assert reservation.result.remaining == 70
        result = await reservation.commit(20)
    assert result.remaining == 80


async def test_context_manager_raises_on_denial(limiter: Limiter) -> None:
    await limiter.hit("team", TOKENS, cost=100)
    with pytest.raises(RateLimitExceeded) as excinfo:
        async with limiter.reserve("team", TOKENS, cost=1):
            pytest.fail("the body must not run")  # pragma: no cover
    assert excinfo.value.result.retry_after > 0


async def test_uncommitted_reservation_keeps_its_estimate(limiter: Limiter) -> None:
    # The handler crashed halfway: the work may have happened, so the
    # estimate stays charged.
    with pytest.raises(ZeroDivisionError):
        async with limiter.reserve("team", TOKENS, cost=30):
            _ = 1 / 0
    assert (await limiter.hit("team", TOKENS)).remaining == 69


async def test_refund_after_the_window_rolled_over_is_dropped(clock: ManualClock) -> None:
    limiter = Limiter(MemoryBackend(clock=clock), FixedWindow())
    clock.advance(9)
    reservation = await limiter.reserve("team", "10/10s", cost=8)
    clock.advance(2)  # the LLM call outlived the window
    await reservation.commit(0)
    # The new window is not inflated by a refund it never charged.
    assert (await limiter.hit("team", "10/10s", cost=10)).allowed
    assert not (await limiter.hit("team", "10/10s")).allowed


class FlakyBackend(MemoryBackend):
    """Fails the first adjustment, like a Redis blip."""

    def __init__(self) -> None:
        super().__init__()
        self.failures = 1

    async def adjust(
        self, algorithm: Algorithm, checks: Sequence[Check], delta: int, charged_at: float
    ) -> Outcome:
        if self.failures:
            self.failures -= 1
            raise BackendError("connection reset")
        return await super().adjust(algorithm, checks, delta, charged_at)


async def test_failed_commit_can_be_retried() -> None:
    limiter = Limiter(FlakyBackend())
    reservation = await limiter.reserve("team", TOKENS, cost=40)
    with pytest.raises(BackendError):
        await reservation.commit(10)
    assert not reservation.settled
    assert (await reservation.commit(10)).remaining == 90


class SlowBackend(MemoryBackend):
    """Yields to the event loop before every adjustment, like a network call."""

    async def adjust(
        self, algorithm: Algorithm, checks: Sequence[Check], delta: int, charged_at: float
    ) -> Outcome:
        await asyncio.sleep(0)
        return await super().adjust(algorithm, checks, delta, charged_at)


async def test_concurrent_commits_apply_only_once() -> None:
    limiter = Limiter(SlowBackend(clock=ManualClock()))
    await limiter.hit("team", TOKENS, cost=50)  # another request's charge
    reservation = await limiter.reserve("team", TOKENS, cost=40)

    first, second = await asyncio.gather(
        reservation.cancel(), reservation.cancel(), return_exceptions=True
    )

    assert isinstance(first, RateLimitResult)
    assert first.remaining == 50
    assert isinstance(second, RuntimeError)
    assert "in progress" in str(second)
    assert reservation.settled
    # Refunded once: the other request's 50 tokens stay charged.
    assert (await limiter.hit("team", TOKENS)).remaining == 49


async def test_repr(limiter: Limiter) -> None:
    reservation = await limiter.reserve("team", TOKENS, cost=60)
    assert repr(reservation) == "<Reservation estimate=60 open>"
    await reservation.commit(60)
    assert repr(reservation) == "<Reservation estimate=60 settled>"
    denied = await limiter.reserve("team", TOKENS, cost=60)
    assert repr(denied) == "<Reservation estimate=60 denied>"
