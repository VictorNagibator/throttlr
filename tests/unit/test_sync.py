"""SyncLimiter: the blocking front end, inline (memory) and on a loop thread."""

import asyncio
import threading
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor

import pytest

from throttlr import (
    BackendError,
    Limiter,
    LimitEvent,
    ManualClock,
    MemoryBackend,
    RateLimitExceeded,
    SyncLimiter,
)
from throttlr.algorithms import Algorithm
from throttlr.backends import Check, Outcome
from throttlr.sync import _run_inline


class AwaitingBackend(MemoryBackend):
    """A memory backend that really suspends, like a network backend.

    It also records the threads it runs on, and whether it was closed.
    """

    def __init__(self, clock: ManualClock) -> None:
        super().__init__(clock=clock)
        self.threads: set[str] = set()
        self.closed = False
        self.down = False

    async def _io(self) -> None:
        await asyncio.sleep(0)
        self.threads.add(threading.current_thread().name)
        if self.down:
            raise BackendError("connection refused")

    async def apply(self, algorithm: Algorithm, checks: Sequence[Check], cost: int) -> Outcome:
        await self._io()
        return await super().apply(algorithm, checks, cost)

    async def adjust(
        self, algorithm: Algorithm, checks: Sequence[Check], delta: int, charged_at: float
    ) -> Outcome:
        await self._io()
        return await super().adjust(algorithm, checks, delta, charged_at)

    async def peek(self, algorithm: Algorithm, checks: Sequence[Check], cost: int) -> Outcome:
        await self._io()
        return await super().peek(algorithm, checks, cost)

    async def reset(self, keys: Sequence[str]) -> None:
        await self._io()
        await super().reset(keys)

    async def aclose(self) -> None:
        await self._io()
        self.closed = True


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture(params=["inline", "loop"])
def limiter(request: pytest.FixtureRequest, clock: ManualClock) -> Iterator[SyncLimiter]:
    if request.param == "inline":
        backend: MemoryBackend = MemoryBackend(clock=clock)
    else:
        backend = AwaitingBackend(clock)
    sync = SyncLimiter(Limiter(backend))
    yield sync
    sync.close()


class TestApi:
    def test_hit(self, limiter: SyncLimiter) -> None:
        assert [limiter.hit("u", "2/minute").allowed for _ in range(3)] == [True, True, False]

    def test_enforce(self, limiter: SyncLimiter) -> None:
        limiter.enforce("u", "1/minute")
        with pytest.raises(RateLimitExceeded) as info:
            limiter.enforce("u", "1/minute")
        assert info.value.result.retry_after == pytest.approx(60)

    def test_peek_and_reset(self, limiter: SyncLimiter) -> None:
        limiter.hit("u", "3/minute", cost=2)
        assert limiter.peek("u", "3/minute").remaining == 1
        limiter.reset("u", "3/minute")
        assert limiter.peek("u", "3/minute").remaining == 3

    def test_invalid_arguments_raise_like_the_async_limiter(self, limiter: SyncLimiter) -> None:
        with pytest.raises(ValueError, match="could never pass"):
            limiter.hit("u", "1/minute", cost=2)
        with pytest.raises(TypeError):
            limiter.reserve(42, "1/minute", cost=1)  # type: ignore[arg-type]

    def test_reservation_commit(self, limiter: SyncLimiter) -> None:
        with limiter.reserve("team", "100/minute", cost=40) as reservation:
            assert reservation.allowed
            assert reservation.estimate == 40
            assert reservation.result.remaining == 60
            assert reservation.commit(10).remaining == 90
        assert reservation.settled

    def test_reservation_cancel(self, limiter: SyncLimiter) -> None:
        reservation = limiter.reserve("team", "100/minute", cost=40)
        assert reservation.cancel().remaining == 100
        assert "settled" in repr(reservation)
        assert reservation.reservation.settled

    def test_denied_reservation(self, limiter: SyncLimiter) -> None:
        limiter.hit("team", "10/minute", cost=10)
        reservation = limiter.reserve("team", "10/minute", cost=5)
        assert not reservation.allowed
        with pytest.raises(RateLimitExceeded), reservation:
            pytest.fail("the body must not run")

    def test_decorator(self, limiter: SyncLimiter) -> None:
        @limiter.limit("1/minute", key=lambda user: f"user:{user}")
        def greet(user: str) -> str:
            return f"hi {user}"

        assert greet("a") == "hi a"
        assert greet("b") == "hi b"
        with pytest.raises(RateLimitExceeded):
            greet("a")
        assert greet.__name__ == "greet"

    def test_decorator_rejects_async_functions(self, limiter: SyncLimiter) -> None:
        with pytest.raises(TypeError, match=r"Limiter\.limit"):

            @limiter.limit("1/minute")
            async def handler() -> None: ...

    def test_decorator_validates_at_decoration_time(self, limiter: SyncLimiter) -> None:
        with pytest.raises(ValueError, match="could never pass"):
            limiter.limit("1/minute", cost=2)


class TestExecution:
    def test_the_memory_backend_runs_inline(self) -> None:
        limiter = SyncLimiter()
        limiter.hit("u", "1/minute")
        assert not limiter._runner.running
        assert isinstance(limiter.limiter.backend, MemoryBackend)

    def test_other_backends_run_on_one_loop_thread(self, clock: ManualClock) -> None:
        backend = AwaitingBackend(clock)
        limiter = SyncLimiter(Limiter(backend))
        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(lambda _: limiter.hit("u", "50/minute"), range(100)))
        assert sum(r.allowed for r in results) == 50
        assert backend.threads == {"throttlr-sync"}
        limiter.close()
        assert backend.closed
        assert not limiter._runner.running

    def test_close_is_idempotent_and_the_limiter_reusable(self, clock: ManualClock) -> None:
        with SyncLimiter(Limiter(AwaitingBackend(clock))) as limiter:
            limiter.hit("u", "5/minute")
        limiter.close()
        assert limiter.hit("u", "5/minute").remaining == 3
        limiter.close()

    def test_close_without_use_starts_no_thread(self, clock: ManualClock) -> None:
        backend = AwaitingBackend(clock)
        SyncLimiter(Limiter(backend)).close()
        assert not backend.closed

    def test_works_inside_a_running_event_loop(self, clock: ManualClock) -> None:
        async def main() -> bool:
            return SyncLimiter(Limiter(AwaitingBackend(clock))).hit("u", "1/minute").allowed

        assert asyncio.run(main())

    def test_backend_failures_follow_the_policy(self, clock: ManualClock) -> None:
        backend = AwaitingBackend(clock)
        backend.down = True
        assert SyncLimiter(Limiter(backend, on_backend_error="allow")).hit("u", "1/s").degraded
        with pytest.raises(BackendError):
            SyncLimiter(Limiter(backend)).hit("u", "1/s")

    def test_a_hook_calling_back_fails_instead_of_deadlocking(self, clock: ManualClock) -> None:
        errors: list[BaseException] = []
        holder: list[SyncLimiter] = []

        def hook(event: LimitEvent) -> None:
            if event.key == "outer":
                try:
                    holder[0].hit("inner", "5/minute")
                except RuntimeError as exc:
                    errors.append(exc)

        limiter = SyncLimiter(Limiter(AwaitingBackend(clock), hooks=[hook]))
        holder.append(limiter)
        limiter.hit("outer", "5/minute")
        limiter.close()
        assert len(errors) == 1
        assert "own event loop" in str(errors[0])

    def test_inline_runner_refuses_a_coroutine_that_suspends(self) -> None:
        async def suspends() -> None:
            await asyncio.sleep(0)

        with pytest.raises(RuntimeError, match="suspended"):
            _run_inline(suspends())

    def test_repr(self) -> None:
        assert repr(SyncLimiter()).startswith("SyncLimiter(Limiter(")


class _BlockingBackend(MemoryBackend):
    """An ``apply`` that waits on a threading.Event, set by the test."""

    def __init__(
        self, clock: ManualClock, *, ignore_cancel: bool = False, expected: int = 1
    ) -> None:
        super().__init__(clock=clock)
        self.entered = threading.Event()
        self.expected = expected
        self.count = 0
        self.release = threading.Event()
        self.ignore_cancel = ignore_cancel

    async def _nap(self) -> None:
        try:
            await asyncio.sleep(0.001)
        except asyncio.CancelledError:
            if not self.ignore_cancel:
                raise

    async def apply(self, algorithm: Algorithm, checks: Sequence[Check], cost: int) -> Outcome:
        self.count += 1
        if self.count >= self.expected:
            self.entered.set()
        while not self.release.is_set():
            await self._nap()
        return await super().apply(algorithm, checks, cost)


def _call_in_thread(limiter: SyncLimiter, errors: list[BaseException]) -> threading.Thread:
    def target() -> None:
        try:
            limiter.hit("k", "5/minute")
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread


def test_close_does_not_hang_calls_in_flight() -> None:
    backend = _BlockingBackend(ManualClock(), expected=3)
    limiter = SyncLimiter(Limiter(backend))
    errors: list[BaseException] = []
    threads = [_call_in_thread(limiter, errors) for _ in range(3)]
    assert backend.entered.wait(5)
    limiter.close()
    for thread in threads:
        thread.join(5)
        assert not thread.is_alive()
    assert len(errors) == 3
    assert all(type(e) is RuntimeError and "closed" in str(e) for e in errors)
    backend.release.set()


def test_close_fails_calls_that_ignore_cancellation() -> None:
    backend = _BlockingBackend(ManualClock(), ignore_cancel=True)
    limiter = SyncLimiter(Limiter(backend))
    errors: list[BaseException] = []
    thread = _call_in_thread(limiter, errors)
    assert backend.entered.wait(5)
    limiter.close(timeout=0.05)
    thread.join(5)
    assert not thread.is_alive()
    assert len(errors) == 1
    assert type(errors[0]) is RuntimeError
    backend.release.set()


def test_close_does_not_wait_for_a_stuck_aclose() -> None:
    class Stuck(AwaitingBackend):
        async def aclose(self) -> None:
            await asyncio.Event().wait()

    limiter = SyncLimiter(Limiter(Stuck(ManualClock())))
    limiter.hit("k", "5/minute")
    done = threading.Thread(target=lambda: limiter.close(timeout=0.05), daemon=True)
    done.start()
    done.join(5)
    assert not done.is_alive()


def test_reuse_after_close_with_calls_in_flight() -> None:
    backend = _BlockingBackend(ManualClock())
    limiter = SyncLimiter(Limiter(backend))
    errors: list[BaseException] = []
    thread = _call_in_thread(limiter, errors)
    assert backend.entered.wait(5)
    limiter.close()
    thread.join(5)
    backend.release.set()
    assert limiter.hit("other", "5/minute").allowed
    limiter.close()


def _hit_recording(limiter: SyncLimiter, bad: list[BaseException]) -> None:
    try:
        limiter.hit("k", "1000000/minute")
    except RuntimeError as exc:
        if "closed" not in str(exc):
            bad.append(exc)
    except BaseException as exc:
        bad.append(exc)


def test_close_racing_with_submission_never_hangs() -> None:
    limiter = SyncLimiter(Limiter(AwaitingBackend(ManualClock())))
    limiter.hit("warm", "1000/minute")
    stop = threading.Event()
    bad: list[BaseException] = []

    def worker() -> None:
        while not stop.is_set():
            _hit_recording(limiter, bad)

    workers = [threading.Thread(target=worker, daemon=True) for _ in range(4)]
    for w in workers:
        w.start()
    for _ in range(20):
        limiter.close()
    stop.set()
    for w in workers:
        w.join(10)
        assert not w.is_alive()
    limiter.close()
    assert bad == []


def test_timeout_error_of_the_backend_is_not_replaced() -> None:
    class TimingOut(MemoryBackend):
        async def apply(self, algorithm: Algorithm, checks: Sequence[Check], cost: int) -> Outcome:
            raise TimeoutError("from the backend")

    with (
        SyncLimiter(Limiter(TimingOut())) as limiter,
        pytest.raises(TimeoutError, match="from the backend"),
    ):
        limiter.hit("u", "1/s")


def test_close_stops_the_loop_when_the_backend_fails_to_close() -> None:
    class BadClose(MemoryBackend):
        async def aclose(self) -> None:
            raise OSError("cannot close")

    limiter = SyncLimiter(Limiter(BadClose()))
    limiter.hit("u", "1/s")
    with pytest.raises(OSError, match="cannot close"):
        limiter.close()
    assert not limiter._runner.running
