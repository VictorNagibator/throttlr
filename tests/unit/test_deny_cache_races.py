"""Denials decided by the backend before a reset or refund must not be cached.

Each test interleaves a hit with a reset or a refund at a chosen point, using
events instead of sleeps.
"""

import asyncio
from collections.abc import Sequence

from throttlr import Algorithm, DenyCache, Limiter, ManualClock, MemoryBackend, Rate
from throttlr.backends import Check, Outcome
from throttlr.result import RateLimitResult

RATE = Rate(2, 86_400)


class Gate:
    """Pauses one backend call: ``reached`` is set, then it waits for ``release``."""

    def __init__(self) -> None:
        self.reached = asyncio.Event()
        self.release = asyncio.Event()
        self.armed = False

    def arm(self) -> None:
        self.armed = True

    async def pause(self) -> None:
        if self.armed:
            self.armed = False
            self.reached.set()
            await self.release.wait()


class GatedBackend(MemoryBackend):
    """A memory backend whose calls can be paused before or after they act."""

    def __init__(self, clock: ManualClock) -> None:
        super().__init__(clock=clock)
        self.apply_after = Gate()
        self.reset_before = Gate()
        self.adjust_before = Gate()

    async def apply(self, algorithm: Algorithm, checks: Sequence[Check], cost: int) -> Outcome:
        outcome = await super().apply(algorithm, checks, cost)
        await self.apply_after.pause()
        return outcome

    async def reset(self, keys: Sequence[str]) -> None:
        await self.reset_before.pause()
        await super().reset(keys)

    async def adjust(
        self, algorithm: Algorithm, checks: Sequence[Check], delta: int, charged_at: float
    ) -> Outcome:
        await self.adjust_before.pause()
        return await super().adjust(algorithm, checks, delta, charged_at)


def make() -> tuple[Limiter, GatedBackend]:
    clock = ManualClock()
    backend = GatedBackend(clock)
    return Limiter(backend, deny_cache=DenyCache(clock=clock)), backend


async def exhaust(limiter: Limiter) -> None:
    for _ in range(2):
        assert (await limiter.hit("k", RATE)).allowed
    assert not (await limiter.hit("k", RATE)).allowed


async def test_hit_denied_while_reset_in_flight_is_forgotten() -> None:
    limiter, backend = make()
    await exhaust(limiter)
    assert limiter.deny_cache is not None
    limiter.deny_cache.clear()
    backend.reset_before.arm()
    reset = asyncio.create_task(limiter.reset("k", RATE))
    await backend.reset_before.reached.wait()  # old state is still there
    assert not (await limiter.hit("k", RATE)).allowed  # denied and cached
    backend.reset_before.release.set()
    await reset
    assert (await limiter.peek("k", RATE)).allowed
    assert (await limiter.hit("k", RATE)).allowed


async def test_hit_evaluated_before_reset_is_not_cached() -> None:
    limiter, backend = make()
    await exhaust(limiter)
    assert limiter.deny_cache is not None
    limiter.deny_cache.clear()
    backend.apply_after.arm()
    hit = asyncio.create_task(limiter.hit("k", RATE))
    await backend.apply_after.reached.wait()  # denied by the old state, reply pending
    await limiter.reset("k", RATE)
    backend.apply_after.release.set()
    stale: RateLimitResult = await hit
    assert not stale.allowed
    assert len(limiter.deny_cache) == 0
    assert (await limiter.hit("k", RATE)).allowed


async def test_hit_evaluated_before_cancel_is_not_cached() -> None:
    limiter, backend = make()
    reservation = await limiter.reserve("k", RATE, cost=2)
    backend.apply_after.arm()
    hit = asyncio.create_task(limiter.hit("k", RATE))
    await backend.apply_after.reached.wait()  # denied: the estimate holds everything
    await reservation.cancel()  # refund
    backend.apply_after.release.set()
    assert not (await hit).allowed
    assert limiter.deny_cache is not None
    assert len(limiter.deny_cache) == 0
    assert (await limiter.hit("k", RATE)).allowed


async def test_hit_denied_while_commit_in_flight_is_forgotten() -> None:
    limiter, backend = make()
    reservation = await limiter.reserve("k", RATE, cost=2)
    backend.adjust_before.arm()
    commit = asyncio.create_task(reservation.commit(0))
    await backend.adjust_before.reached.wait()
    assert not (await limiter.hit("k", RATE)).allowed  # cached
    backend.adjust_before.release.set()
    await commit
    assert (await limiter.hit("k", RATE)).allowed


async def test_unrelated_key_is_still_cached_after_forget() -> None:
    limiter, backend = make()
    assert limiter.deny_cache is not None
    other = Rate(1, 86_400)
    await limiter.hit("o", other)
    backend.apply_after.arm()
    hit = asyncio.create_task(limiter.hit("o", other))
    await backend.apply_after.reached.wait()
    await limiter.reset("k", RATE)  # another key
    backend.apply_after.release.set()
    assert not (await hit).allowed
    assert len(limiter.deny_cache) == 1


def test_store_without_token_is_unconditional() -> None:
    cache = DenyCache()
    check = Check("a", RATE)
    denied = RateLimitResult(
        allowed=False, limit=2, remaining=0, reset_after=10, retry_after=10, rate=RATE
    )
    cache.forget([check])
    cache.store([check], [denied], 1)
    assert len(cache) == 1


def test_tombstones_are_bounded_and_err_towards_not_storing() -> None:
    cache = DenyCache(max_size=2)
    checks = [Check(k, RATE) for k in "abc"]
    denied = RateLimitResult(
        allowed=False, limit=2, remaining=0, reset_after=10, retry_after=10, rate=RATE
    )
    token = cache.token()
    for check in checks:
        cache.forget([check])  # the third drops the tombstone of "a"
    assert len(cache._tombstones) == 2
    cache.store([Check("zzz", RATE)], [denied], 1, token)  # older than the floor
    assert len(cache) == 0
    cache.store([Check("zzz", RATE)], [denied], 1, cache.token())
    assert len(cache) == 1
    token = cache.token()
    cache.clear()
    cache.store([Check("zzz", RATE)], [denied], 1, token)
    assert len(cache) == 0
