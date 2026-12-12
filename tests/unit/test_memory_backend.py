import asyncio
import threading

import pytest

from throttlr import ManualClock, Rate
from throttlr.algorithms import FixedWindow, TokenBucket
from throttlr.backends import Backend, Check, MemoryBackend


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def backend(clock: ManualClock) -> MemoryBackend:
    return MemoryBackend(clock=clock)


def test_satisfies_protocol(backend: MemoryBackend) -> None:
    assert isinstance(backend, Backend)


def test_rejects_invalid_sweep_interval() -> None:
    with pytest.raises(ValueError, match="sweep_every"):
        MemoryBackend(sweep_every=0)


async def test_commits_state_between_calls(backend: MemoryBackend) -> None:
    check = Check("k", Rate(2, 10))
    first, second, third = [
        (await backend.apply(FixedWindow(), [check], 1)).results[0] for _ in range(3)
    ]
    assert (first.remaining, second.remaining) == (1, 0)
    assert not third.allowed


async def test_compound_is_all_or_nothing(backend: MemoryBackend) -> None:
    fast, slow = Check("fast", Rate(10, 1)), Check("slow", Rate(1, 100))
    # Exhaust the slow rate; the fast one still has 9 tokens.
    await backend.apply(TokenBucket(), [fast, slow], 1)
    # Denied by "slow": "fast" must NOT be charged.
    results = (await backend.apply(TokenBucket(), [fast, slow], 1)).results
    assert [r.allowed for r in results] == [True, False]
    fast_only = await backend.apply(TokenBucket(), [fast], 1)
    assert fast_only.results[0].remaining == 8  # 10 - 1 (first call) - 1 (this call)


async def test_reports_evaluation_time(backend: MemoryBackend, clock: ManualClock) -> None:
    clock.advance(42)
    outcome = await backend.apply(FixedWindow(), [Check("k", Rate(1, 10))], 1)
    assert outcome.now == 42


async def test_state_expires(backend: MemoryBackend, clock: ManualClock) -> None:
    check = Check("k", Rate(1, 10))
    await backend.apply(FixedWindow(), [check], 1)
    clock.advance(10)
    (result,) = (await backend.apply(FixedWindow(), [check], 1)).results
    assert result.allowed


async def test_sweep_reclaims_memory(clock: ManualClock) -> None:
    backend = MemoryBackend(clock=clock, sweep_every=3)
    await backend.apply(FixedWindow(), [Check("a", Rate(1, 1))], 1)
    await backend.apply(FixedWindow(), [Check("b", Rate(1, 1))], 1)
    assert len(backend) == 2
    clock.advance(5)
    await backend.apply(FixedWindow(), [Check("c", Rate(1, 1))], 1)  # 3rd op sweeps
    assert len(backend) == 1


async def test_clear(backend: MemoryBackend) -> None:
    await backend.apply(FixedWindow(), [Check("a", Rate(1, 1))], 1)
    await backend.clear()
    assert len(backend) == 0


async def test_no_overshoot_under_asyncio_concurrency(backend: MemoryBackend) -> None:
    check = Check("k", Rate(100, 60))
    results = await asyncio.gather(*(backend.apply(TokenBucket(), [check], 1) for _ in range(1000)))
    assert sum(r.results[0].allowed for r in results) == 100


def test_no_overshoot_under_thread_concurrency(backend: MemoryBackend) -> None:
    check = Check("k", Rate(100, 60))
    allowed = 0
    counter_lock = threading.Lock()

    def worker() -> None:
        nonlocal allowed
        # Each thread runs its own event loop against the shared backend.
        for _ in range(50):
            (result,) = asyncio.run(backend.apply(FixedWindow(), [check], 1)).results
            if result.allowed:
                with counter_lock:
                    allowed += 1

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert allowed == 100


def test_repr(backend: MemoryBackend) -> None:
    assert "keys=0" in repr(backend)


async def test_adjust_commits_every_check_unconditionally(backend: MemoryBackend) -> None:
    fast, slow = Check("fast", Rate(10, 1)), Check("slow", Rate(2, 100))
    charged = await backend.apply(TokenBucket(), [fast, slow], 2)

    refunded = await backend.adjust(TokenBucket(), [fast, slow], -1, charged.now)
    assert [r.remaining for r in refunded.results] == [9, 1]

    # An extra charge is never refused, even when it puts "slow" in debt.
    extra = await backend.adjust(TokenBucket(), [fast, slow], 5, charged.now)
    assert all(r.allowed for r in extra.results)
    assert [r.remaining for r in extra.results] == [4, 0]
    (denied,) = (await backend.apply(TokenBucket(), [slow], 1)).results
    assert not denied.allowed
