"""Storage keys and Redis Cluster: every rate of one call must share a slot."""

from collections.abc import Sequence

import pytest
from hypothesis import given
from hypothesis import strategies as st
from redis.crc import key_slot

from throttlr import GCRA, Algorithm, Limiter, MemoryBackend, Rate, SlidingLog
from throttlr.backends import Check, Outcome

RATES = (Rate(10, 1), Rate(100, 60), Rate(1000, 86_400))


class RecordingBackend:
    """A memory backend that records the storage keys it is asked about."""

    def __init__(self) -> None:
        self.inner = MemoryBackend()
        self.keys: list[list[str]] = []

    async def apply(self, algorithm: Algorithm, checks: Sequence[Check], cost: int) -> Outcome:
        self.keys.append([check.key for check in checks])
        return await self.inner.apply(algorithm, checks, cost)

    async def adjust(
        self, algorithm: Algorithm, checks: Sequence[Check], delta: int, charged_at: float
    ) -> Outcome:
        return await self.inner.adjust(algorithm, checks, delta, charged_at)

    async def peek(self, algorithm: Algorithm, checks: Sequence[Check], cost: int) -> Outcome:
        self.keys.append([check.key for check in checks])
        return await self.inner.peek(algorithm, checks, cost)

    async def reset(self, keys: Sequence[str]) -> None:
        self.keys.append(list(keys))
        await self.inner.reset(keys)

    async def clear(self) -> None:
        await self.inner.clear()


def slots(keys: list[str]) -> set[int]:
    return {key_slot(key.encode()) for key in keys}


keys = st.text(min_size=1).filter(lambda k: not k.startswith("}"))
prefixes = st.text(min_size=1).filter(lambda p: "{" not in p and "}" not in p)


@given(key=keys, prefix=prefixes)
async def test_all_rates_of_a_call_share_a_slot(key: str, prefix: str) -> None:
    for algorithm in (GCRA(), SlidingLog()):
        backend = RecordingBackend()
        limiter = Limiter(backend, algorithm, prefix=prefix)
        await limiter.hit(key, *RATES)
        assert len(slots(backend.keys[-1])) == 1


@pytest.mark.parametrize("key", ["a}b", "{x}", "{", "a{b}c", "x}"])
async def test_braces_inside_keys(key: str) -> None:
    backend = RecordingBackend()
    await Limiter(backend).hit(key, *RATES)
    assert len(slots(backend.keys[-1])) == 1


async def test_the_slot_follows_the_key() -> None:
    backend = RecordingBackend()
    limiter = Limiter(backend)
    await limiter.hit("user:42", RATES[0])
    await limiter.hit("user:42", RATES[1])
    assert slots(backend.keys[0]) == slots(backend.keys[1]) == {key_slot(b"user:42")}


@pytest.mark.parametrize("key", ["}", "}user"])
async def test_keys_starting_with_a_closing_brace_are_rejected(key: str) -> None:
    with pytest.raises(ValueError, match="must not start with"):
        await Limiter().hit(key, "1/s")
