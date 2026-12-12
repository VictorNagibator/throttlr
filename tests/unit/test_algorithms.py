"""Unit tests for the pure algorithm transitions (no backend, no clock)."""

import pytest

from throttlr import Rate
from throttlr.algorithms import (
    GCRA,
    Algorithm,
    Decision,
    FixedWindow,
    SlidingLog,
    SlidingWindow,
    State,
    TokenBucket,
)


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


@pytest.mark.parametrize(
    "algorithm",
    [
        FixedWindow(),
        SlidingWindow(),
        SlidingLog(),
        TokenBucket(),
        GCRA(),
    ],
)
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


class TestGCRA:
    rate = Rate(4, 2)  # burst of 4, one request every 0.5 s

    def test_allows_burst_then_steady_rate(self) -> None:
        decisions = run(GCRA(), self.rate, [(0, 1)] * 5 + [(0.5, 1), (0.5, 1)])
        assert [d.allowed for d in decisions] == [True] * 4 + [False, True, False]
        assert [d.remaining for d in decisions[:4]] == [3, 2, 1, 0]

    def test_state_is_a_single_timestamp(self) -> None:
        (decision,) = run(GCRA(), self.rate, [(10, 3)])
        # Three requests of debt, paid off at 0.5 s each.
        assert decision.state == (11.5,)
        assert decision.reset_after == pytest.approx(1.5)
        assert decision.ttl == decision.reset_after

    def test_retry_after_is_exact(self) -> None:
        algorithm = GCRA()
        first = algorithm.evaluate(None, self.rate, 4, 0.0)
        denied = algorithm.evaluate(first.state, self.rate, 3, 0.1)
        assert not denied.allowed
        assert denied.retry_after == pytest.approx(1.4)
        assert denied.reset_after == pytest.approx(1.9)
        assert algorithm.evaluate(first.state, self.rate, 3, 0.1 + denied.retry_after).allowed

    def test_idle_time_is_not_banked(self) -> None:
        decisions = run(GCRA(), self.rate, [(0, 1), (1000, 4), (1000, 1)])
        assert [d.allowed for d in decisions] == [True, True, False]

    def test_denial_does_not_move_the_tat(self) -> None:
        algorithm = GCRA()
        denied = algorithm.evaluate((12.0,), self.rate, 1, 10.0)
        assert not denied.allowed
        assert denied.state == (12.0,)

    def test_float_noise_does_not_cause_false_denials(self) -> None:
        # Same scenario as the token bucket test: the debt converts to
        # 7.0000000000000009 tokens spent instead of 7.
        now = 0.7 - 0.4
        decision = GCRA().evaluate((1.0,), Rate(10, 1), 3, now)
        assert decision.allowed
        assert decision.remaining == 0

    @pytest.mark.parametrize(
        "hits",
        [
            [(0, 4), (0.3, 1), (0.6, 2), (2.0, 4)],
            [(0, 1), (0.1, 1), (0.2, 1), (0.25, 3), (5, 2)],
        ],
    )
    def test_matches_token_bucket(self, hits: list[tuple[float, int]]) -> None:
        gcra = run(GCRA(), self.rate, hits)
        bucket = run(TokenBucket(), self.rate, hits)
        for g, b in zip(gcra, bucket, strict=True):
            assert (g.allowed, g.remaining) == (b.allowed, b.remaining)
            assert g.retry_after == pytest.approx(b.retry_after)
            assert g.reset_after == pytest.approx(b.reset_after)


class TestSlidingWindow:
    rate = Rate(3, 10)

    def test_admits_up_to_limit_then_denies(self) -> None:
        decisions = run(SlidingWindow(), self.rate, [(1, 1)] * 4)
        assert [d.allowed for d in decisions] == [True, True, True, False]
        assert [d.remaining for d in decisions] == [2, 1, 0, 0]

    def test_blocks_the_fixed_window_boundary_burst(self) -> None:
        # FixedWindow admits both of these (see TestFixedWindow).
        first, second = run(SlidingWindow(), self.rate, [(9.99, 3), (10.01, 3)])
        assert first.allowed
        assert not second.allowed
        # The previous window must slide out completely to fit 3 again.
        assert second.retry_after == pytest.approx(9.99)

    def test_previous_window_is_weighted_by_overlap(self) -> None:
        # At t=17 the sliding window still covers 30% of window 0.
        _, decision = run(SlidingWindow(), self.rate, [(5, 3), (17, 1)])
        assert decision.allowed
        assert decision.remaining == 1  # floor(3 - 0.9 - 1)
        assert decision.state == (1.0, 1.0, 3.0)
        assert decision.reset_after == pytest.approx(13)
        assert decision.ttl == decision.reset_after

    def test_retry_after_waits_for_previous_window_to_slide_out(self) -> None:
        _, denied = run(SlidingWindow(), self.rate, [(5, 3), (12, 1)])
        assert not denied.allowed
        assert denied.retry_after == pytest.approx(10 / 3 - 2)
        assert denied.reset_after == pytest.approx(8)  # only the previous window counts
        assert denied.remaining == 0

    def test_retry_after_waits_for_next_window_when_current_is_full(self) -> None:
        algorithm = SlidingWindow()
        first = algorithm.evaluate(None, self.rate, 3, 1.0)
        denied = algorithm.evaluate(first.state, self.rate, 1, 2.0)
        assert not denied.allowed
        assert denied.retry_after == pytest.approx(8 + 10 / 3)
        assert denied.reset_after == pytest.approx(18)
        assert algorithm.evaluate(first.state, self.rate, 1, 2.0 + denied.retry_after).allowed

    def test_state_older_than_previous_window_is_ignored(self) -> None:
        decision = SlidingWindow().evaluate((0.0, 3.0, 3.0), self.rate, 3, 25.0)
        assert decision.allowed
        assert decision.state == (2.0, 3.0, 0.0)


class TestSlidingLog:
    rate = Rate(3, 10)

    def test_admits_up_to_limit_then_denies(self) -> None:
        decisions = run(SlidingLog(), self.rate, [(1, 1), (2, 1), (3, 1), (4, 1)])
        assert [d.allowed for d in decisions] == [True, True, True, False]
        assert [d.remaining for d in decisions] == [2, 1, 0, 0]

    def test_is_exact_at_window_boundaries(self) -> None:
        # Neither the fixed window burst nor the sliding window approximation:
        # the first entries leave the window exactly one period later.
        decisions = run(SlidingLog(), self.rate, [(9.99, 3), (10.01, 1), (19.99, 3)])
        assert [d.allowed for d in decisions] == [True, False, True]
        assert decisions[1].retry_after == pytest.approx(9.98)

    def test_retry_after_frees_just_enough_entries(self) -> None:
        *_, denied = run(SlidingLog(), self.rate, [(1, 1), (2, 1), (3, 1), (4, 2)])
        assert not denied.allowed
        # Cost 2 needs the two oldest entries (t=1 and t=2) to leave.
        assert denied.retry_after == pytest.approx(8)
        assert denied.reset_after == pytest.approx(9)
        assert denied.state == (1.0, 1.0, 2.0, 1.0, 3.0, 1.0)

    def test_retry_after_is_exact(self) -> None:
        algorithm = SlidingLog()
        first = algorithm.evaluate(None, self.rate, 3, 0.1)
        denied = algorithm.evaluate(first.state, self.rate, 1, 0.2)
        assert algorithm.evaluate(first.state, self.rate, 1, 0.2 + denied.retry_after).allowed

    def test_same_instant_requests_share_an_entry(self) -> None:
        *_, last = run(SlidingLog(), self.rate, [(5, 1), (5, 1), (6, 1)])
        assert last.state == (5.0, 2.0, 6.0, 1.0)
        assert last.reset_after == 10
        assert last.ttl == 10

    def test_expired_entries_are_dropped(self) -> None:
        decision = SlidingLog().evaluate((1.0, 2.0, 8.0, 1.0), self.rate, 2, 12.0)
        assert decision.allowed
        assert decision.state == (8.0, 1.0, 12.0, 2.0)


ALL_ALGORITHMS = [FixedWindow(), SlidingWindow(), SlidingLog(), TokenBucket(), GCRA()]


@pytest.mark.parametrize("algorithm", ALL_ALGORITHMS, ids=lambda a: a.name)
class TestAdjust:
    """Behaviour every algorithm's adjust() shares; specifics are tested below."""

    rate = Rate(4, 10)

    def test_full_refund_restores_the_quota(self, algorithm: Algorithm) -> None:
        charged = algorithm.evaluate(None, self.rate, 3, 1.0)
        refunded = algorithm.adjust(charged.state, self.rate, -3, 1.0, charged_at=1.0)
        assert refunded.allowed
        assert refunded.remaining == 4
        assert algorithm.evaluate(refunded.state, self.rate, 4, 1.0).allowed

    def test_partial_refund(self, algorithm: Algorithm) -> None:
        charged = algorithm.evaluate(None, self.rate, 3, 1.0)
        refunded = algorithm.adjust(charged.state, self.rate, -2, 1.0, charged_at=1.0)
        assert refunded.remaining == 3

    def test_refund_never_exceeds_a_full_quota(self, algorithm: Algorithm) -> None:
        refunded = algorithm.adjust(None, self.rate, -10, 1.0, charged_at=1.0)
        assert refunded.remaining == 4
        # A full burst still passes, and nothing beyond it.
        burst = algorithm.evaluate(refunded.state, self.rate, 4, 1.0)
        assert burst.allowed
        assert not algorithm.evaluate(burst.state, self.rate, 1, 1.0).allowed

    def test_extra_charge_puts_the_quota_in_debt(self, algorithm: Algorithm) -> None:
        charged = algorithm.evaluate(None, self.rate, 4, 1.0)
        extra = algorithm.adjust(charged.state, self.rate, 4, 1.0, charged_at=1.0)
        assert extra.allowed
        assert extra.remaining == 0
        assert extra.reset_after > 0
        assert extra.ttl == extra.reset_after

        denied = algorithm.evaluate(extra.state, self.rate, 1, 1.0)
        assert not denied.allowed
        assert denied.remaining == 0
        # The debt is paid off by the time retry_after says so.
        later = 1.0 + denied.retry_after
        assert algorithm.evaluate(extra.state, self.rate, 1, later).allowed

    def test_zero_delta_changes_nothing(self, algorithm: Algorithm) -> None:
        charged = algorithm.evaluate(None, self.rate, 1, 1.0)
        same = algorithm.adjust(charged.state, self.rate, 0, 1.0, charged_at=1.0)
        assert same.remaining == charged.remaining
        assert same.state == charged.state


class TestAdjustSpecifics:
    rate = Rate(4, 10)

    @pytest.mark.parametrize("algorithm", [TokenBucket(), GCRA()], ids=lambda a: a.name)
    def test_debt_takes_longer_than_a_period_to_pay_off(self, algorithm: Algorithm) -> None:
        charged = algorithm.evaluate(None, self.rate, 4, 0.0)
        extra = algorithm.adjust(charged.state, self.rate, 4, 0.0, charged_at=0.0)
        denied = algorithm.evaluate(extra.state, self.rate, 1, 0.0)
        # 4 tokens of debt + 1 for the request, at 2.5 s per token.
        assert denied.retry_after == pytest.approx(12.5)
        assert extra.reset_after == pytest.approx(20)

    @pytest.mark.parametrize("algorithm", [TokenBucket(), GCRA()], ids=lambda a: a.name)
    def test_tokens_are_fungible_across_time(self, algorithm: Algorithm) -> None:
        # The refund arrives after some refill: capped at capacity, not lost.
        charged = algorithm.evaluate(None, self.rate, 4, 0.0)
        refunded = algorithm.adjust(charged.state, self.rate, -2, 5.0, charged_at=0.0)
        assert refunded.remaining == 4  # 2 refilled + 2 refunded

    def test_fixed_window_drops_refunds_for_past_windows(self) -> None:
        algorithm = FixedWindow()
        charged = algorithm.evaluate(None, self.rate, 3, 1.0)
        late = algorithm.adjust(charged.state, self.rate, -3, 12.0, charged_at=1.0)
        assert late.state == (1.0, 0.0)  # window 1 never saw the charge

    def test_fixed_window_charges_extra_to_the_current_window(self) -> None:
        algorithm = FixedWindow()
        charged = algorithm.evaluate(None, self.rate, 3, 1.0)
        extra = algorithm.adjust(charged.state, self.rate, 2, 12.0, charged_at=1.0)
        assert extra.state == (1.0, 2.0)
        assert extra.remaining == 2

    def test_sliding_window_refunds_into_the_previous_window(self) -> None:
        algorithm = SlidingWindow()
        charged = algorithm.evaluate(None, self.rate, 3, 5.0)
        refunded = algorithm.adjust(charged.state, self.rate, -3, 12.0, charged_at=5.0)
        assert refunded.state == (1.0, 0.0, 0.0)
        assert refunded.remaining == 4
        assert refunded.reset_after == 0

    def test_sliding_window_partial_refund_keeps_the_weighted_rest(self) -> None:
        algorithm = SlidingWindow()
        charged = algorithm.evaluate(None, self.rate, 3, 5.0)
        refunded = algorithm.adjust(charged.state, self.rate, -1, 12.0, charged_at=5.0)
        assert refunded.state == (1.0, 0.0, 2.0)
        assert refunded.remaining == 2  # floor(4 - 2 * 0.8)
        assert refunded.reset_after == pytest.approx(8)

    def test_sliding_window_drops_refunds_for_older_windows(self) -> None:
        algorithm = SlidingWindow()
        charged = algorithm.evaluate(None, self.rate, 3, 5.0)
        extra = algorithm.adjust(charged.state, self.rate, 1, 25.0, charged_at=5.0)
        late = algorithm.adjust(extra.state, self.rate, -3, 26.0, charged_at=5.0)
        assert late.state == (2.0, 1.0, 0.0)

    def test_sliding_log_refunds_the_original_entry(self) -> None:
        algorithm = SlidingLog()
        state = (1.0, 2.0, 2.0, 1.0)
        refunded = algorithm.adjust(state, self.rate, -1, 3.0, charged_at=1.0)
        assert refunded.state == (1.0, 1.0, 2.0, 1.0)
        assert refunded.reset_after == pytest.approx(9)

    def test_sliding_log_drops_refunds_for_expired_entries(self) -> None:
        algorithm = SlidingLog()
        state = (1.0, 2.0, 8.0, 1.0)
        late = algorithm.adjust(state, self.rate, -2, 12.0, charged_at=1.0)
        assert late.state == (8.0, 1.0)

    def test_sliding_log_logs_extra_charges_now(self) -> None:
        algorithm = SlidingLog()
        extra = algorithm.adjust((1.0, 2.0), self.rate, 3, 4.0, charged_at=1.0)
        assert extra.state == (1.0, 2.0, 4.0, 3.0)
        merged = algorithm.adjust(extra.state, self.rate, 1, 4.0, charged_at=1.0)
        assert merged.state == (1.0, 2.0, 4.0, 4.0)
        assert merged.remaining == 0


def test_reprs() -> None:
    assert repr(FixedWindow()) == "FixedWindow()"
    assert repr(TokenBucket()) == "TokenBucket()"
    assert repr(GCRA()) == "GCRA()"
    assert repr(SlidingWindow()) == "SlidingWindow()"
    assert repr(SlidingLog()) == "SlidingLog()"
