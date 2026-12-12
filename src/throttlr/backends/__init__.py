"""Storage backends.

All backends implement the :class:`Backend` protocol.

:class:`RedisBackend` needs the optional ``redis`` package, so it is loaded
lazily (PEP 562 module ``__getattr__``): ``import throttlr`` and
``from throttlr.backends import MemoryBackend`` work without Redis installed,
while ``from throttlr.backends import RedisBackend`` still works when it is.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from throttlr.backends.base import Backend, Check, Outcome
from throttlr.backends.memory import MemoryBackend

if TYPE_CHECKING:
    from throttlr.backends.redis import RedisBackend

__all__ = ["Backend", "Check", "MemoryBackend", "Outcome", "RedisBackend"]


def __getattr__(name: str) -> object:
    if name == "RedisBackend":
        try:
            from throttlr.backends.redis import RedisBackend
        except ImportError as exc:  # pragma: no cover - depends on the environment
            raise ImportError(
                'RedisBackend requires the "redis" extra: pip install "throttlr[redis]"'
            ) from exc
        return RedisBackend
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
