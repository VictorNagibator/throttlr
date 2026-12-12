"""Rate limiting algorithms.

All algorithms implement the :class:`Algorithm` protocol, so they are
interchangeable in a :class:`~throttlr.Limiter`.
"""

from throttlr.algorithms.base import Algorithm, Decision, State
from throttlr.algorithms.fixed_window import FixedWindow
from throttlr.algorithms.token_bucket import TokenBucket

__all__ = ["Algorithm", "Decision", "FixedWindow", "State", "TokenBucket"]
