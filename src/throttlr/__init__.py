"""throttlr: async-first, distributed rate limiting.

The public API is re-exported here, so user code only ever needs
``from throttlr import ...``. Anything not listed in ``__all__`` is an
implementation detail and may change without notice.
"""

from throttlr.algorithms import (
    GCRA,
    Algorithm,
    FixedWindow,
    SlidingLog,
    SlidingWindow,
    TokenBucket,
)
from throttlr.backends import Backend, MemoryBackend
from throttlr.clock import Clock, ManualClock, MonotonicClock
from throttlr.exceptions import BackendError, RateLimitExceeded, RateParseError, ThrottlrError
from throttlr.limiter import Limiter, RateSpec
from throttlr.rate import Rate
from throttlr.reservation import Reservation
from throttlr.result import RateLimitResult

# Single source of truth for the package version; hatchling reads it at build time.
__version__ = "0.0.1"

__all__ = [
    "GCRA",
    "Algorithm",
    "Backend",
    "BackendError",
    "Clock",
    "FixedWindow",
    "Limiter",
    "ManualClock",
    "MemoryBackend",
    "MonotonicClock",
    "Rate",
    "RateLimitExceeded",
    "RateLimitResult",
    "RateParseError",
    "RateSpec",
    "Reservation",
    "SlidingLog",
    "SlidingWindow",
    "ThrottlrError",
    "TokenBucket",
    "__version__",
]
