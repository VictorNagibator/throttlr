"""Unit tests for the pure algorithm transitions (no backend, no clock)."""

import pytest

from throttlr import Rate
from throttlr.algorithms import Algorithm, Decision, FixedWindow, State, TokenBucket


def run(algorithm: Algorithm, rate: Rate, hits: list[tuple[float, int]]) -> list[Decision]:
    """Feed (time, cost) hits through an algorithm, committing like a backend would."""
    state: State | None = None
    decisions = []
    for now, cost in hits:
        decision = algorithm.evaluate(state, rate, cost, now)
        if decision.allowed:
            state = decision.state
        decisions.append(decision)
    return decisions


@pytest.mark.parametrize("algorithm", [FixedWindow(), TokenBucket()])
def test_satisfies_protocol(algorithm: Algorithm) -> None:
    assert isinstance(algorithm, Algorithm)
    assert algorithm.name


class TestFixedWindow:
    rate = Rate(3, 10)

    def test_admits_up_to_limit_then_denies(self) -> None:
        decisions = run(FixedWindow(), self.rate, [(1, 1)] * 4)
        assert [d.allowed for d in decisions] == [True, True, True, False]
        assert [d.remaining for d in decisions] == [2, 1, 0, 0]

    def test_denial_retry_after_points_to_window_end(self) -> None:
        *_, denied = run(FixedWindow(), self.rate, [(2, 3), (4, 1)])
        assert not denied.allowed
        assert denied.retry_after == pytest.approx(6)
        assert denied.reset_after == pytest.approx(6)

    def test_counter_resets_in_next_window(self) -> None:
        decisions = run(FixedWindow(), self.rate, [(9.9, 3), (10.0, 3)])
        assert all(d.allowed for d in decisions)
        assert decisions[1].reset_after == pytest.approx(10)

    def test_known_boundary_burst(self) -> None:
        # Documented weakness: 2x limit within a fraction of a second.
        decisions = run(FixedWindow(), self.rate, [(9.99, 3), (10.01, 3)])
        assert all(d.allowed for d in decisions)

    def test_weighted_cost(self) -> None:
        decisions = run(FixedWindow(), self.rate, [(0, 2), (0, 2), (0, 1)])
        assert [d.allowed for d in decisions] == [True, False, True]

    def test_ttl_matches_window_end(self) -> None:
        (decision,) = run(FixedWindow(), self.rate, [(7, 1)])
        assert decision.ttl == pytest.approx(3)
        assert decision.state == (0.0, 1.0)


class TestTokenBucket:
    rate = Rate(4, 2)  # capacity 4, one token every 0.5 s

    def test_full_bucket_allows_burst(self) -> None:
        decisions = run(TokenBucket(), self.rate, [(0, 1)] * 5)
        assert [d.allowed for d in decisions] == [True] * 4 + [False]
        assert [d.remaining for d in decisions] == [3, 2, 1, 0, 0]

    def test_refills_continuously(self) -> None:
        decisions = run(TokenBucket(), self.rate, [(0, 4), (0.49, 1), (0.5, 1)])
        assert [d.allowed for d in decisions] == [True, False, True]

    def test_retry_after_is_time_to_missing_tokens(self) -> None:
        *_, denied = run(TokenBucket(), self.rate, [(0, 4), (0.25, 2)])
        # 0.5 tokens refilled; 1.5 missing at 0.5 s per token.
        assert denied.retry_after == pytest.approx(0.75)
        assert denied.remaining == 0

    def test_retry_after_is_exact(self) -> None:
        algorithm = TokenBucket()
        first = algorithm.evaluate(None, self.rate, 4, 0.0)
        denied = algorithm.evaluate(first.state, self.rate, 3, 0.1)
        retry = algorithm.evaluate(first.state, self.rate, 3, 0.1 + denied.retry_after)
        assert retry.allowed

    def test_never_exceeds_capacity_after_long_idle(self) -> None:
        decisions = run(TokenBucket(), self.rate, [(0, 1), (1000, 4), (1000, 1)])
        assert [d.allowed for d in decisions] == [True, True, False]

    def test_reset_after_and_ttl(self) -> None:
        (decision,) = run(TokenBucket(), self.rate, [(0, 3)])
        assert decision.reset_after == pytest.approx(1.5)
        assert decision.ttl == decision.reset_after

    def test_float_noise_does_not_cause_false_denials(self) -> None:
        # 0.7 - 0.4 == 0.29999999999999993, so the refill computes
        # 2.9999999999999996 tokens: without a tolerance, 3 would be denied.
        now = 0.7 - 0.4
        assert now < 0.3
        decision = TokenBucket().evaluate((0.0, 0.0), Rate(10, 1), 3, now)
        assert decision.allowed
        assert decision.remaining == 0

    def test_clock_going_backwards_does_not_drain(self) -> None:
        algorithm = TokenBucket()
        decision = algorithm.evaluate((2.0, 10.0), self.rate, 2, 5.0)
        assert decision.allowed


def test_reprs() -> None:
    assert repr(FixedWindow()) == "FixedWindow()"
    assert repr(TokenBucket()) == "TokenBucket()"
