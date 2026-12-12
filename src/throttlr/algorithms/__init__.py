"""Rate limiting algorithms.

All algorithms implement the :class:`Algorithm` protocol, so they are
interchangeable in a :class:`~throttlr.Limiter`.
"""

from throttlr.algorithms.base import Algorithm, Decision, State
from throttlr.algorithms.fixed_window import FixedWindow
from throttlr.algorithms.gcra import GCRA
from throttlr.algorithms.sliding_log import SlidingLog
from throttlr.algorithms.sliding_window import SlidingWindow
from throttlr.algorithms.token_bucket import TokenBucket

__all__ = [
    "GCRA",
    "Algorithm",
    "Decision",
    "FixedWindow",
    "SlidingLog",
    "SlidingWindow",
    "State",
    "TokenBucket",
]
