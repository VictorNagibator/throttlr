import pytest

import throttlr
from throttlr import BackendError, RateLimitExceeded, RateLimitResult, RateParseError, ThrottlrError


def make(**overrides: object) -> RateLimitResult:
    fields: dict[str, object] = {"allowed": True, "limit": 10, "remaining": 5, "reset_after": 1.0}
    fields.update(overrides)
    return RateLimitResult(**fields)  # type: ignore[arg-type]


class TestRateLimitResult:
    def test_defaults(self) -> None:
        result = make()
        assert result.retry_after == 0.0
        assert result.shadow is False

    def test_denied_result_carries_retry_after(self) -> None:
        result = make(allowed=False, remaining=0, retry_after=2.5)
        assert result.retry_after == 2.5

    @pytest.mark.parametrize(
        ("overrides", "message"),
        [
            ({"remaining": -1}, "remaining"),
            ({"reset_after": -0.1}, "reset_after"),
            ({"allowed": False, "retry_after": -1.0}, "retry_after"),
            ({"allowed": True, "retry_after": 1.0}, "allowed result"),
        ],
    )
    def test_invariants(self, overrides: dict[str, object], message: str) -> None:
        with pytest.raises(ValueError, match=message):
            make(**overrides)

    def test_is_immutable(self) -> None:
        result = make()
        with pytest.raises(AttributeError):
            result.allowed = False  # type: ignore[misc]


class TestExceptions:
    @pytest.mark.parametrize("exc_type", [RateParseError, BackendError, RateLimitExceeded])
    def test_hierarchy(self, exc_type: type[Exception]) -> None:
        assert issubclass(exc_type, ThrottlrError)

    def test_rate_limit_exceeded_keeps_result(self) -> None:
        result = make(allowed=False, remaining=0, retry_after=1.25)
        exc = RateLimitExceeded(result)
        assert exc.result is result
        assert "1.250s" in str(exc)


def test_version_is_exposed() -> None:
    assert isinstance(throttlr.__version__, str)
    assert "__version__" in throttlr.__all__
