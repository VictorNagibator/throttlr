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
from throttlr.breaker import BreakerState, CircuitBreaker
from throttlr.clock import Clock, ManualClock, MonotonicClock
from throttlr.deny_cache import DenyCache
from throttlr.exceptions import (
    BackendError,
    CircuitOpenError,
    RateLimitExceeded,
    RateParseError,
    ThrottlrError,
)
from throttlr.hooks import Hook, LimitEvent
from throttlr.limiter import FailurePolicy, Limiter, RateSpec
from throttlr.rate import Rate
from throttlr.reservation import Reservation
from throttlr.result import RateLimitResult
from throttlr.sync import SyncLimiter, SyncReservation

# Single source of truth for the package version; hatchling reads it at build time.
__version__ = "0.1.1"

__all__ = [
    "GCRA",
    "Algorithm",
    "Backend",
    "BackendError",
    "BreakerState",
    "CircuitBreaker",
    "CircuitOpenError",
    "Clock",
    "DenyCache",
    "FailurePolicy",
    "FixedWindow",
    "Hook",
    "LimitEvent",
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
    "SyncLimiter",
    "SyncReservation",
    "ThrottlrError",
    "TokenBucket",
    "__version__",
]
