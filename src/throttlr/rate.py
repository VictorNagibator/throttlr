"""Rates: *how much* cost is allowed *per how much* time.

A :class:`Rate` is a plain value object. It knows nothing about storage or
algorithms; it only describes a quota. "Cost" is an abstract unit: usually one
request, but it can just as well be LLM tokens, bytes or credits, which is why
the attribute is called ``limit`` and not ``requests``.

Rates are written as compact human-readable strings::

    Rate.parse("10/second")       # 10 per 1 second
    Rate.parse("100 per 5 min")   # 100 per 5 minutes
    Rate.parse("50000/h")         # e.g. 50k LLM tokens per hour
    Rate.parse_many("10/s; 1000/day")  # a compound limit
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Final

from throttlr.exceptions import RateParseError

__all__ = ["Rate"]

# Seconds per unit. Plural forms ("minutes", "hrs") are handled by stripping a
# trailing "s" during lookup, so only singular spellings are listed here.
_UNIT_SECONDS: Final[dict[str, float]] = {
    "ms": 0.001,
    "millisecond": 0.001,
    "s": 1.0,
    "sec": 1.0,
    "second": 1.0,
    "m": 60.0,
    "min": 60.0,
    "minute": 60.0,
    "h": 3600.0,
    "hr": 3600.0,
    "hour": 3600.0,
    "d": 86400.0,
    "day": 86400.0,
}

# Units used when rendering a rate back to a string, largest first.
_FORMAT_UNITS: Final[tuple[tuple[str, float], ...]] = (
    ("d", 86400.0),
    ("h", 3600.0),
    ("m", 60.0),
    ("s", 1.0),
    ("ms", 0.001),
)

# "<limit> (/|per) [<count>] <unit>", e.g. "10/s", "100 per 5 minutes".
_RATE_RE: Final[re.Pattern[str]] = re.compile(
    r"""
    ^\s*
    (?P<limit>\d+)
    \s*(?:/|\bper\b)\s*
    (?P<count>\d+(?:\.\d+)?)?
    \s*
    (?P<unit>[a-z]+)
    \s*$
    """,
    re.IGNORECASE | re.VERBOSE,
)

# Separators accepted between rates in a compound definition.
_MANY_SEP_RE: Final[re.Pattern[str]] = re.compile(r"[;,]")


def _unit_to_seconds(unit: str) -> float | None:
    """Resolve a unit name (singular or plural, any case) to seconds."""
    unit = unit.lower()
    if unit in _UNIT_SECONDS:
        return _UNIT_SECONDS[unit]
    # "seconds" -> "second", "hrs" -> "hr". Done *after* the exact lookup so
    # that "ms" and "s" are not mangled.
    if unit.endswith("s"):
        return _UNIT_SECONDS.get(unit[:-1])
    return None


@dataclass(frozen=True, slots=True)
class Rate:
    """``limit`` units of cost per ``period`` seconds.

    Attributes:
        limit: Maximum total cost allowed within one period. Must be positive.
        period: Length of the period in seconds. Must be positive and finite.

    Example:
        >>> r = Rate(100, 60)
        >>> str(r)
        '100/m'
        >>> r.emission_interval
        0.6
    """

    limit: int
    period: float

    def __post_init__(self) -> None:
        # ``bool`` is a subclass of ``int``; ``Rate(True, 1)`` is surely a bug.
        if isinstance(self.limit, bool) or not isinstance(self.limit, int):
            raise TypeError(f"limit must be an int, got {type(self.limit).__name__}")
        if self.limit <= 0:
            raise ValueError(f"limit must be positive, got {self.limit}")
        if not math.isfinite(self.period) or self.period <= 0:
            raise ValueError(f"period must be positive and finite, got {self.period}")
        # Normalise ints to float so that Rate(1, 60) == Rate(1, 60.0) and
        # hashing is consistent. object.__setattr__ is the standard way to
        # assign inside a frozen dataclass.
        object.__setattr__(self, "period", float(self.period))

    # ------------------------------------------------------------------
    # Alternative constructors
    # ------------------------------------------------------------------
    @classmethod
    def parse(cls, value: str) -> Rate:
        """Parse a rate string.

        Accepted forms: ``"10/second"``, ``"10/s"``, ``"10 per second"``,
        ``"100/5m"``, ``"100 per 5 minutes"``, ``"1/1.5s"``. Units: ms, s, m,
        h, d and their long/plural spellings, case-insensitive.

        Args:
            value: The string to parse.

        Returns:
            The parsed rate.

        Raises:
            RateParseError: If the string is malformed, the unit is unknown or
                the resulting values are not positive.
        """
        match = _RATE_RE.match(value)
        if match is None:
            raise RateParseError(
                f"invalid rate {value!r}; expected e.g. '10/second' or '100 per 5 minutes'"
            )

        unit_seconds = _unit_to_seconds(match["unit"])
        if unit_seconds is None:
            raise RateParseError(f"unknown time unit {match['unit']!r} in rate {value!r}")

        count = float(match["count"]) if match["count"] else 1.0
        try:
            return cls(int(match["limit"]), count * unit_seconds)
        except ValueError as exc:  # e.g. "0/s" or "10/0s"
            raise RateParseError(f"invalid rate {value!r}: {exc}") from exc

    @classmethod
    def parse_many(cls, value: str) -> tuple[Rate, ...]:
        """Parse a compound definition such as ``"10/s; 1000/day"``.

        Rates may be separated by ``;`` or ``,``. A compound limit allows a
        request only if *every* rate allows it.

        Raises:
            RateParseError: If the string is empty or any part is invalid.
        """
        parts = [p for p in _MANY_SEP_RE.split(value) if p.strip()]
        if not parts:
            raise RateParseError(f"no rates found in {value!r}")
        return tuple(cls.parse(p) for p in parts)

    @classmethod
    def per(cls, limit: int, period: timedelta) -> Rate:
        """Build a rate from a :class:`~datetime.timedelta`.

        Example:
            >>> Rate.per(5, timedelta(minutes=1))
            Rate(limit=5, period=60.0)
        """
        return cls(limit, period.total_seconds())

    # ------------------------------------------------------------------
    # Derived values used by the algorithms
    # ------------------------------------------------------------------
    @property
    def emission_interval(self) -> float:
        """Seconds that one unit of cost "occupies" when traffic is perfectly smooth.

        This is the ``T`` parameter of GCRA and the refill interval of a token
        bucket: a rate of 10/s emits one unit every 0.1 s.
        """
        return self.period / self.limit

    # ------------------------------------------------------------------
    # Rendering
    # ------------------------------------------------------------------
    def __str__(self) -> str:
        """Render in the canonical short form accepted by :meth:`parse`.

        The largest unit that divides the period evenly is chosen, so
        ``Rate(10, 300)`` becomes ``"10/5m"`` and ``str`` round-trips through
        ``parse`` exactly.
        """
        for name, seconds in _FORMAT_UNITS:
            count = self.period / seconds
            # A small tolerance absorbs float noise such as 0.1 * 3 != 0.3.
            if count >= 1 and abs(count - round(count)) < 1e-9:
                n = round(count)
                return f"{self.limit}/{name}" if n == 1 else f"{self.limit}/{n}{name}"
        # Not a whole number of any unit (e.g. 1.5 ms): fall back to seconds.
        # repr() may use an exponent ("1e-05"), which parse() rejects; spell
        # it out. Periods whose repr has no exponent render exactly as before.
        text = repr(self.period)
        if "e" in text:
            text = format(Decimal(text), "f")
        return f"{self.limit}/{text}s"
