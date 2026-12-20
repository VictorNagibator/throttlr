"""A blocking front end to :class:`~throttlr.Limiter`, for code without an event loop.

Flask and Django views, Celery tasks, scripts and CLI tools are mostly
synchronous. :class:`SyncLimiter` gives them the same limiter, with the same
backends, guarantees and keys, through blocking methods::

    from throttlr import Limiter
    from throttlr.sync import SyncLimiter

    limiter = SyncLimiter(Limiter())
    result = limiter.hit("user:42", "10/second; 1000/day")

How calls run depends on the backend:

* :class:`~throttlr.backends.MemoryBackend` never waits for anything, so its
  calls run directly in the calling thread, with no event loop and no
  measurable overhead.
* Any other backend, e.g. :class:`~throttlr.backends.RedisBackend`, runs on
  an event loop that the sync limiter starts in a background thread on first
  use. Each call hands its work to that loop and blocks until it is done:
  about the cost of one thread switch on top of the backend call. One loop
  serves every thread of the process, so a threaded server shares one
  connection pool.

An asyncio Redis client is bound to the loop it first runs on. Give a sync
limiter **its own** backend, and do not use that backend from async code too.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import functools
import inspect
import os
import threading
from collections.abc import Callable, Coroutine
from types import TracebackType
from typing import Any, ParamSpec, TypeVar

from throttlr.backends.memory import MemoryBackend
from throttlr.exceptions import RateLimitExceeded
from throttlr.limiter import Limiter, RateSpec, _normalize_rates, _validate_cost
from throttlr.reservation import Reservation
from throttlr.result import RateLimitResult

__all__ = ["SyncLimiter", "SyncReservation"]

P = ParamSpec("P")
R = TypeVar("R")
T = TypeVar("T")


class SyncLimiter:
    """Blocking methods over an async :class:`~throttlr.Limiter`.

    Args:
        limiter: The limiter to drive. Defaults to ``Limiter()``, in memory.
            All of its settings apply: algorithm, prefix, shadow mode, failure
            policy, circuit breaker, hooks and deny-cache. Hooks run on the
            limiter's event loop thread, or in the calling thread with the
            memory backend.

    The methods mirror :class:`~throttlr.Limiter`'s and raise the same
    exceptions. A sync limiter is safe to share between threads.

    Call :meth:`close` on shutdown, or use the limiter as a context manager:
    it closes the backend (if the backend has an ``aclose()``, as
    :class:`~throttlr.backends.RedisBackend` does) and stops the event loop
    thread.

    Note:
        A process forked after the loop thread started (e.g. a Gunicorn
        worker with ``--preload``) starts its own loop on first use, but
        Redis connections opened before the fork belong to the parent's
        loop. Make the first call after forking, or create the backend in
        the worker.

    Example:
        .. code-block:: python

            from throttlr import Limiter
            from throttlr.backends import RedisBackend
            from throttlr.sync import SyncLimiter

            limiter = SyncLimiter(Limiter(RedisBackend.from_url("redis://localhost:6379/0")))
            limiter.enforce("user:42", "10/second")
            ...
            limiter.close()
    """

    __slots__ = ("_inline", "_limiter", "_runner")

    def __init__(self, limiter: Limiter | None = None) -> None:
        self._limiter = limiter if limiter is not None else Limiter()
        # Only the exact class: a subclass may await something real.
        self._inline = type(self._limiter.backend) is MemoryBackend
        self._runner = _LoopThread()

    @property
    def limiter(self) -> Limiter:
        """The async limiter behind this one."""
        return self._limiter

    # ------------------------------------------------------------------
    # Core API
    # ------------------------------------------------------------------
    def hit(self, key: str, *rates: RateSpec, cost: int = 1) -> RateLimitResult:
        """Blocking :meth:`Limiter.hit <throttlr.Limiter.hit>`."""
        return self._run(lambda: self._limiter.hit(key, *rates, cost=cost))

    def enforce(self, key: str, *rates: RateSpec, cost: int = 1) -> RateLimitResult:
        """Blocking :meth:`Limiter.enforce <throttlr.Limiter.enforce>`."""
        return self._run(lambda: self._limiter.enforce(key, *rates, cost=cost))

    def peek(self, key: str, *rates: RateSpec, cost: int = 1) -> RateLimitResult:
        """Blocking :meth:`Limiter.peek <throttlr.Limiter.peek>`."""
        return self._run(lambda: self._limiter.peek(key, *rates, cost=cost))

    def reset(self, key: str, *rates: RateSpec) -> None:
        """Blocking :meth:`Limiter.reset <throttlr.Limiter.reset>`."""
        self._run(lambda: self._limiter.reset(key, *rates))

    def reserve(self, key: str, *rates: RateSpec, cost: int) -> SyncReservation:
        """Charge an estimated cost now and correct it once the real cost is known.

        Blocking :meth:`Limiter.reserve <throttlr.Limiter.reserve>`. The
        estimate is charged when this method is called. Check ``allowed`` on
        the result, or use it in a ``with`` block, which raises
        :class:`~throttlr.RateLimitExceeded` on denial (except in shadow
        mode)::

            with limiter.reserve("team:7", "200000/minute", cost=4_000) as r:
                response = client.complete(prompt)
                r.commit(response.usage.total_tokens)

        Raises:
            TypeError: For the same invalid arguments as :meth:`hit`.
            ValueError: For the same invalid arguments as :meth:`hit`.
            BackendError: As for :meth:`hit`.
        """
        pending = self._limiter.reserve(key, *rates, cost=cost)

        async def make() -> Reservation:
            return await pending

        return SyncReservation(self, self._run(make))

    # ------------------------------------------------------------------
    # Decorator
    # ------------------------------------------------------------------
    def limit(
        self,
        *rates: RateSpec,
        key: str | Callable[..., str] | None = None,
        cost: int = 1,
    ) -> Callable[[Callable[P, R]], Callable[P, R]]:
        """Decorate a regular function so that every call is rate limited.

        The same as :meth:`Limiter.limit <throttlr.Limiter.limit>`, for
        functions that are not ``async``.

        Raises:
            TypeError: At decoration time, if the function is ``async``: use
                the async limiter's decorator for it.
            RateLimitExceeded: At call time, if the limit is exceeded (never
                in shadow mode).

        Example:
            >>> limiter = SyncLimiter()
            >>> @limiter.limit("5/minute", key=lambda email: f"login:{email}")
            ... def send_login_code(email: str) -> None: ...
        """
        normalized = _normalize_rates(rates)
        _validate_cost(cost, normalized)

        def decorator(func: Callable[P, R]) -> Callable[P, R]:
            if inspect.iscoroutinefunction(func):
                raise TypeError(
                    f"SyncLimiter.limit is for regular functions, got the async {func!r}; "
                    "use Limiter.limit for it"
                )
            static_key = key if isinstance(key, str) else f"{func.__module__}.{func.__qualname__}"

            @functools.wraps(func)
            def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
                call_key = key(*args, **kwargs) if callable(key) else static_key
                self.enforce(call_key, normalized, cost=cost)
                return func(*args, **kwargs)

            return wrapper

        return decorator

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def close(self, timeout: float = 5.0) -> None:
        """Close the backend, if it has an ``aclose()``, and stop the loop thread.

        Safe to call more than once. A closed limiter may be used again: it
        starts a new loop, but a closed backend stays closed.

        No caller ever hangs because of ``close()``. Calls still in flight on
        other threads are cancelled and raise ``RuntimeError("the SyncLimiter
        was closed ...")``; let them finish first if you need their result.
        ``close()`` itself waits at most about ``timeout`` seconds for the
        backend's ``aclose()`` and for the cancelled calls to wind down, so a
        stuck backend delays it by a bounded time.

        Args:
            timeout: Seconds to wait for each of those stages.
        """
        aclose = getattr(self._limiter.backend, "aclose", None)
        try:
            if aclose is not None and (self._inline or self._runner.running):
                with contextlib.suppress(TimeoutError):  # stuck: stop the loop anyway
                    if self._inline:
                        self._run(aclose)
                    else:
                        self._runner.run(aclose, timeout)
        finally:
            self._runner.stop(timeout)

    def __enter__(self) -> SyncLimiter:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def _run(self, factory: Callable[[], Coroutine[Any, Any, T]]) -> T:
        """Run the coroutine ``factory()`` returns, to completion, and return its value."""
        if self._inline:
            return _run_inline(factory())
        return self._runner.run(factory)

    def __repr__(self) -> str:
        return f"SyncLimiter({self._limiter!r})"


class SyncReservation:
    """A :class:`~throttlr.Reservation` with blocking ``commit`` and ``cancel``.

    Created by :meth:`SyncLimiter.reserve`. As a context manager it raises
    :class:`~throttlr.RateLimitExceeded` on entry if the estimate was denied
    (never in shadow mode); leaving the block without committing keeps the
    estimate, as with the async reservation.
    """

    __slots__ = ("_limiter", "_reservation")

    def __init__(self, limiter: SyncLimiter, reservation: Reservation) -> None:
        self._limiter = limiter
        self._reservation = reservation

    @property
    def reservation(self) -> Reservation:
        """The async reservation behind this one."""
        return self._reservation

    @property
    def result(self) -> RateLimitResult:
        """The decision on the estimate."""
        return self._reservation.result

    @property
    def estimate(self) -> int:
        """The cost charged up front."""
        return self._reservation.estimate

    @property
    def allowed(self) -> bool:
        """Whether the estimate was admitted (and charged)."""
        return self._reservation.allowed

    @property
    def settled(self) -> bool:
        """Whether the reservation can no longer be committed or cancelled."""
        return self._reservation.settled

    def commit(self, actual: int) -> RateLimitResult:
        """Blocking :meth:`Reservation.commit <throttlr.Reservation.commit>`."""
        return self._limiter._run(lambda: self._reservation.commit(actual))

    def cancel(self) -> RateLimitResult:
        """Blocking :meth:`Reservation.cancel <throttlr.Reservation.cancel>`."""
        return self._limiter._run(self._reservation.cancel)

    def __enter__(self) -> SyncReservation:
        if not self.allowed and not self.result.shadow:
            raise RateLimitExceeded(self.result)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        return None

    def __repr__(self) -> str:
        return repr(self._reservation).replace("<Reservation", "<SyncReservation", 1)


def _run_inline(coro: Coroutine[Any, Any, T]) -> T:
    """Run a coroutine that never suspends, without an event loop.

    The limiter's code awaits nothing but the backend, and the memory backend
    awaits nothing at all, so the whole call finishes in one step.
    """
    try:
        coro.send(None)
    except StopIteration as stop:
        value: T = stop.value
        return value
    coro.close()
    raise RuntimeError("the backend suspended; SyncLimiter can run it inline only if it does not")


class _Serving:
    """One running loop thread, with the calls that are still in flight on it."""

    __slots__ = ("closing", "futures", "loop", "pid", "thread")

    def __init__(self, loop: asyncio.AbstractEventLoop, thread: threading.Thread) -> None:
        self.loop = loop
        self.thread = thread
        self.pid = os.getpid()
        self.closing = False
        self.futures: set[concurrent.futures.Future[Any]] = set()


def _closed_error() -> RuntimeError:
    return RuntimeError("the SyncLimiter was closed while this call was in flight")


class _LoopThread:
    """An event loop in a daemon thread, started on first use."""

    __slots__ = ("_lock", "_serving")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._serving: _Serving | None = None

    @property
    def running(self) -> bool:
        """Whether this process has a loop thread."""
        serving = self._serving
        return serving is not None and serving.pid == os.getpid()

    def run(
        self,
        factory: Callable[[], Coroutine[Any, Any, T]],
        timeout: float | None = None,
    ) -> T:
        """Run ``factory()`` on the loop and block until it is done.

        Raises:
            RuntimeError: If :meth:`stop` ends the call before it finishes.
            TimeoutError: If ``timeout`` passes first; the call is cancelled.
        """
        # Submitting under the lock means stop() cannot stop or close the loop
        # between getting it and handing the coroutine over.
        with self._lock:
            serving = self._ensure()
            if threading.current_thread() is serving.thread:
                # A hook calling back into the sync limiter would wait for itself.
                raise RuntimeError("a SyncLimiter cannot be called from its own event loop thread")
            future = asyncio.run_coroutine_threadsafe(factory(), serving.loop)
            serving.futures.add(future)
        future.add_done_callback(serving.futures.discard)
        try:
            return future.result(timeout)
        except concurrent.futures.TimeoutError:
            if future.done():
                raise  # the call's own TimeoutError, not ours
            future.cancel()
            raise TimeoutError("the call did not finish in time") from None
        except BaseException as exc:
            if serving.closing and isinstance(
                exc, (asyncio.CancelledError, concurrent.futures.CancelledError)
            ):
                raise _closed_error() from None
            # E.g. KeyboardInterrupt while waiting: do not leave the call running.
            future.cancel()
            raise

    def stop(self, timeout: float = 5.0) -> None:
        """Cancel the calls in flight, stop the loop and wait for its thread.

        Waits at most about ``timeout`` seconds for the calls to wind down.
        Whatever is still pending then is failed with ``RuntimeError`` from
        here, so no caller stays blocked, even behind a task that ignores
        cancellation.
        """
        with self._lock:
            serving, self._serving = self._serving, None
            if serving is None or serving.pid != os.getpid():
                return
            serving.closing = True
        loop = serving.loop

        async def drain() -> None:
            try:
                tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
                for task in tasks:
                    task.cancel()
                if tasks:
                    await asyncio.wait(tasks, timeout=timeout)
                await asyncio.wait_for(loop.shutdown_asyncgens(), timeout)
            except BaseException:
                pass
            finally:
                loop.stop()

        loop.call_soon_threadsafe(lambda: loop.create_task(drain()))
        serving.thread.join(timeout * 2 + 1)
        if not serving.thread.is_alive():
            loop.close()
        for future in tuple(serving.futures):
            with contextlib.suppress(concurrent.futures.InvalidStateError):
                future.set_exception(_closed_error())

    def _ensure(self) -> _Serving:
        """Return the running loop, starting one (again, after a fork) if needed.

        The caller holds the lock.
        """
        serving = self._serving
        if serving is None or serving.pid != os.getpid():
            loop = asyncio.new_event_loop()
            ready = threading.Event()

            def serve() -> None:
                asyncio.set_event_loop(loop)
                loop.call_soon(ready.set)
                loop.run_forever()

            thread = threading.Thread(target=serve, name="throttlr-sync", daemon=True)
            thread.start()
            ready.wait()
            serving = self._serving = _Serving(loop, thread)
        return serving
