"""throttlr: async-first, distributed rate limiting.

The public API is re-exported here, so user code only ever needs
``from throttlr import ...``. Anything not listed in ``__all__`` is an
implementation detail and may change without notice.
"""

from throttlr.clock import Clock, ManualClock, MonotonicClock
from throttlr.exceptions import BackendError, RateLimitExceeded, RateParseError, ThrottlrError
from throttlr.rate import Rate
from throttlr.result import RateLimitResult

# Single source of truth for the package version; hatchling reads it at build time.
__version__ = "0.0.1"

__all__ = [
    "BackendError",
    "Clock",
    "ManualClock",
    "MonotonicClock",
    "Rate",
    "RateLimitExceeded",
    "RateLimitResult",
    "RateParseError",
    "ThrottlrError",
    "__version__",
]
