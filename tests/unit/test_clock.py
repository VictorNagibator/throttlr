import pytest

from throttlr import Clock, ManualClock, MonotonicClock


def test_monotonic_clock_never_goes_back() -> None:
    clock = MonotonicClock()
    readings = [clock.now() for _ in range(1000)]
    assert readings == sorted(readings)


def test_manual_clock_starts_where_told() -> None:
    assert ManualClock().now() == 0.0
    assert ManualClock(start=42).now() == 42.0


def test_manual_clock_advances_only_on_request() -> None:
    clock = ManualClock()
    clock.advance(1.5)
    clock.advance(0)
    assert clock.now() == 1.5
    assert clock.now() == 1.5  # reading has no side effects


def test_manual_clock_refuses_time_travel() -> None:
    clock = ManualClock(start=10)
    with pytest.raises(ValueError, match="backwards"):
        clock.advance(-1)
    assert clock.now() == 10


@pytest.mark.parametrize("clock", [MonotonicClock(), ManualClock()])
def test_clocks_satisfy_protocol(clock: Clock) -> None:
    assert isinstance(clock, Clock)


def test_reprs() -> None:
    assert repr(MonotonicClock()) == "MonotonicClock()"
    assert repr(ManualClock(start=2)) == "ManualClock(now=2.0)"
