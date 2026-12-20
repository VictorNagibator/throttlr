from datetime import timedelta

import pytest
from hypothesis import assume, given
from hypothesis import strategies as st

from throttlr import Rate, RateParseError


class TestParse:
    @pytest.mark.parametrize(
        ("text", "limit", "period"),
        [
            ("10/second", 10, 1.0),
            ("10/s", 10, 1.0),
            ("10/sec", 10, 1.0),
            ("10/seconds", 10, 1.0),
            ("10 per second", 10, 1.0),
            ("  10 / S  ", 10, 1.0),
            ("5/ms", 5, 0.001),
            ("5/milliseconds", 5, 0.001),
            ("100/m", 100, 60.0),
            ("100/minute", 100, 60.0),
            ("100 per 5 minutes", 100, 300.0),
            ("100/5m", 100, 300.0),
            ("1/1.5s", 1, 1.5),
            ("1000/h", 1000, 3600.0),
            ("1000/hrs", 1000, 3600.0),
            ("1000/HOUR", 1000, 3600.0),
            ("50000/day", 50000, 86400.0),
            ("7/2d", 7, 172800.0),
        ],
    )
    def test_valid(self, text: str, limit: int, period: float) -> None:
        assert Rate.parse(text) == Rate(limit, period)

    @pytest.mark.parametrize(
        "text",
        ["", "10", "/s", "ten/s", "10/", "10 s", "-1/s", "10/-1s", "10/s/s", "10 perminute"],
    )
    def test_malformed(self, text: str) -> None:
        with pytest.raises(RateParseError, match="invalid rate"):
            Rate.parse(text)

    @pytest.mark.parametrize("text", ["10/fortnight", "10/xs", "10/yr"])
    def test_unknown_unit(self, text: str) -> None:
        with pytest.raises(RateParseError, match="unknown time unit"):
            Rate.parse(text)

    @pytest.mark.parametrize("text", ["0/s", "10/0s", "10/0.0m"])
    def test_non_positive_values(self, text: str) -> None:
        with pytest.raises(RateParseError, match="must be positive"):
            Rate.parse(text)

    def test_parse_error_is_value_error(self) -> None:
        # Callers who only know about ValueError must still be able to catch it.
        with pytest.raises(ValueError):  # noqa: PT011
            Rate.parse("nonsense")


class TestParseMany:
    def test_semicolon_and_comma(self) -> None:
        expected = (Rate(10, 1), Rate(1000, 86400))
        assert Rate.parse_many("10/s; 1000/day") == expected
        assert Rate.parse_many("10/s,1000/day") == expected

    def test_single_and_trailing_separator(self) -> None:
        assert Rate.parse_many("10/s;") == (Rate(10, 1),)

    @pytest.mark.parametrize("text", ["", " ; , "])
    def test_empty(self, text: str) -> None:
        with pytest.raises(RateParseError, match="no rates"):
            Rate.parse_many(text)

    def test_one_bad_part_fails_all(self) -> None:
        with pytest.raises(RateParseError):
            Rate.parse_many("10/s; oops")


class TestConstruction:
    def test_per_timedelta(self) -> None:
        assert Rate.per(5, timedelta(minutes=2)) == Rate(5, 120)

    def test_period_is_normalised_to_float(self) -> None:
        rate = Rate(1, 60)
        assert isinstance(rate.period, float)
        assert rate == Rate(1, 60.0)
        assert hash(rate) == hash(Rate(1, 60.0))

    @pytest.mark.parametrize(("limit", "period"), [(0, 1), (-1, 1), (1, 0), (1, -0.5)])
    def test_rejects_non_positive(self, limit: int, period: float) -> None:
        with pytest.raises(ValueError, match="must be positive"):
            Rate(limit, period)

    @pytest.mark.parametrize("limit", [True, 1.5, "10"])
    def test_rejects_non_int_limit(self, limit: object) -> None:
        with pytest.raises(TypeError, match="limit must be an int"):
            Rate(limit, 1)  # type: ignore[arg-type]

    def test_is_immutable(self) -> None:
        rate = Rate(1, 1)
        with pytest.raises(AttributeError):
            rate.limit = 2  # type: ignore[misc]

    def test_emission_interval(self) -> None:
        assert Rate(10, 1).emission_interval == pytest.approx(0.1)
        assert Rate(100, 60).emission_interval == pytest.approx(0.6)


class TestStr:
    @pytest.mark.parametrize(
        ("rate", "text"),
        [
            (Rate(10, 1), "10/s"),
            (Rate(10, 300), "10/5m"),
            (Rate(10, 3600), "10/h"),
            (Rate(10, 7200), "10/2h"),
            (Rate(10, 86400), "10/d"),
            (Rate(10, 90), "10/90s"),
            (Rate(10, 0.25), "10/250ms"),
        ],
    )
    def test_canonical_form(self, rate: Rate, text: str) -> None:
        assert str(rate) == text

    def test_fallback_for_sub_millisecond_periods(self) -> None:
        assert str(Rate(1, 0.0005)) == "1/0.0005s"


# Property-based test: for *any* valid rate, rendering and parsing it back must
# give the same rate. This catches float-formatting edge cases that hand-picked
# examples never would.
@given(
    limit=st.integers(min_value=1, max_value=10**9),
    count=st.integers(min_value=1, max_value=10**6),
    unit=st.sampled_from(["ms", "s", "m", "h", "d"]),
)
def test_str_parse_roundtrip(limit: int, count: int, unit: str) -> None:
    rate = Rate.parse(f"{limit}/{count}{unit}")
    assert Rate.parse(str(rate)) == rate


class TestNonFinitePeriod:
    @pytest.mark.parametrize("period", [float("inf"), float("-inf"), float("nan")])
    def test_constructor_rejects(self, period: float) -> None:
        with pytest.raises(ValueError, match="finite"):
            Rate(1, period)

    def test_parse_overflow_is_parse_error(self) -> None:
        with pytest.raises(RateParseError):
            Rate.parse("5/" + "9" * 400 + "s")


class TestRenderingRoundTrip:
    @pytest.mark.parametrize(
        ("period", "text"),
        [
            (1e-5, "1/0.00001s"),
            (1.5e-7, "1/0.00000015s"),
            (1e16 + 2, "1/10000000000000002s"),
            (1.5, "1/1500ms"),
            (0.0015, "1/0.0015s"),
        ],
    )
    def test_no_exponent(self, period: float, text: str) -> None:
        assert str(Rate(1, period)) == text
        assert Rate.parse(text) == Rate(1, period)

    @given(
        limit=st.integers(1, 10**6),
        digits=st.integers(1, 10**9),
        scale=st.integers(0, 6),
    )
    def test_str_round_trips(self, limit: int, digits: int, scale: int) -> None:
        # Decimal-looking periods (digits / 10**scale). Arbitrary floats are
        # excluded on purpose: the whole-unit tolerance in __str__ makes nearly
        # equal periods (1.0 and 1.0000000000000002) render alike, and
        # n * 0.001 is not always the float nearest to the decimal n/1000, so
        # periods rendered in ms (e.g. 30.9 -> "30900ms" -> 30.900000000000002)
        # are skipped.
        rate = Rate(limit, digits / 10**scale)
        assume(not str(rate).endswith("ms"))
        assert Rate.parse(str(rate)) == rate
