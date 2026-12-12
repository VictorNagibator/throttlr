"""Storage backends.

All backends implement the :class:`Backend` protocol. Backends with optional
third-party dependencies (Redis) are imported from their own modules so that
``import throttlr`` never requires them.
"""

from throttlr.backends.base import Backend, Check
from throttlr.backends.memory import MemoryBackend

__all__ = ["Backend", "Check", "MemoryBackend"]
