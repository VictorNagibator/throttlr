import pytest

from throttlr import Rate, RateLimitResult
from throttlr.headers import _sf_string, rate_limit_headers


def result(**overrides: object) -> RateLimitResult:
    fields: dict[str, object] = {
        "allowed": True,
        "limit": 10,
        "remaining": 7,
        "reset_after": 0.4,
        "rate": Rate(10, 1),
    }
    fields.update(overrides)
    return RateLimitResult(**fields)  # type: ignore[arg-type]


class TestIetf:
    def test_single_policy(self) -> None:
        assert rate_limit_headers(result()) == {
            "RateLimit-Policy": '"10/s";q=10;w=1',
            "RateLimit": '"10/s";r=7;t=1',
        }

    def test_compound_lists_all_policies_and_names_binding_one(self) -> None:
        binding = result(limit=1000, remaining=3, reset_after=3600.2, rate=Rate(1000, 86400))
        headers = rate_limit_headers(binding, [Rate(10, 1), Rate(1000, 86400)])
        assert headers["RateLimit-Policy"] == '"10/s";q=10;w=1, "1000/d";q=1000;w=86400'
        assert headers["RateLimit"] == '"1000/d";r=3;t=3601'

    def test_sub_second_window_is_rounded_up(self) -> None:
        headers = rate_limit_headers(result(rate=Rate(5, 0.25)))
        assert headers["RateLimit-Policy"] == '"5/250ms";q=5;w=1'

    def test_result_without_rate(self) -> None:
        headers = rate_limit_headers(result(rate=None))
        assert headers == {"RateLimit": '"default";r=7;t=1'}


def test_legacy_style() -> None:
    assert rate_limit_headers(result(reset_after=2.0), style="legacy") == {
        "X-RateLimit-Limit": "10",
        "X-RateLimit-Remaining": "7",
        "X-RateLimit-Reset": "2",
    }


def test_no_style_only_retry_after() -> None:
    assert rate_limit_headers(result(), style=None) == {}
    denied = result(allowed=False, remaining=0, retry_after=2.1)
    assert rate_limit_headers(denied, style=None) == {"Retry-After": "3"}


@pytest.mark.parametrize(("retry_after", "header"), [(0.0, "1"), (0.01, "1"), (59.5, "60")])
def test_retry_after_is_rounded_up_and_at_least_one(retry_after: float, header: str) -> None:
    denied = result(allowed=False, remaining=0, retry_after=retry_after)
    assert rate_limit_headers(denied)["Retry-After"] == header


def test_sf_string_escaping() -> None:
    assert _sf_string('a"b\\c') == '"a\\"b\\\\c"'


def test_unknown_style_is_rejected() -> None:
    with pytest.raises(ValueError, match="'ietf', 'legacy' or None"):
        rate_limit_headers(result(), style="IETF")  # type: ignore[arg-type]
