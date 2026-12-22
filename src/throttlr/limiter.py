"""The public entry point: :class:`Limiter`."""

from __future__ import annotations

import dataclasses
import functools
import inspect
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from typing import Literal, ParamSpec, TypeAlias, TypeVar, get_args

from throttlr.algorithms.base import Algorithm
from throttlr.algorithms.token_bucket import TokenBucket
from throttlr.backends.base import Backend, Check
from throttlr.backends.memory import MemoryBackend
from throttlr.breaker import CircuitBreaker, failure_logger
from throttlr.deny_cache import DenyCache
from throttlr.exceptions import BackendError, CircuitOpenError, RateLimitExceeded
from throttlr.hooks import Hook, LimitEvent, Operation, emit
from throttlr.rate import Rate
from throttlr.reservation import PendingReservation, Reservation
from throttlr.result import RateLimitResult

__all__ = ["FailurePolicy", "Limiter", "RateSpec"]

#: Would-be denials of a limiter in shadow mode are logged here, at WARNING.
#: A dedicated logger, so it can be routed or silenced on its own.
shadow_logger = logging.getLogger("throttlr.shadow")

#: Anything that describes one or more rates: a :class:`Rate`, a string such
#: as ``"10/s"`` or ``"10/s; 1000/day"``, or an iterable of rates (e.g. the
#: tuple returned by :meth:`Rate.parse_many`).
RateSpec: TypeAlias = Rate | str | Iterable[Rate]

#: What a limiter does when its backend fails: admit the request, deny it, or
#: raise :class:`~throttlr.BackendError` to the caller.
FailurePolicy: TypeAlias = Literal["allow", "deny", "raise"]

P = ParamSpec("P")
R = TypeVar("R")


class Limiter:
    """Checks and consumes rate limits.

    Args:
        backend: Where state is stored. Defaults to a fresh
            :class:`~throttlr.backends.MemoryBackend`.
        algorithm: How limits are computed. Defaults to
            :class:`~throttlr.algorithms.TokenBucket`, a good general-purpose
            choice: smooth, no boundary bursts, tolerant of short spikes.
        prefix: Namespace for storage keys, so several limiters (or several
            applications) can share one Redis without collisions.
        shadow: Run the full algorithm and count requests as usual, but never
            block: results carry the would-be verdict in ``allowed`` and have
            ``shadow=True``; :meth:`enforce`, :meth:`limit`, ``async with
            reserve(...)`` and the HTTP integrations let every request through,
            and each would-be denial is logged to the ``throttlr.shadow``
            logger. Use it to measure a new limit on live traffic before
            enforcing it.
        on_backend_error: What to do when the backend fails
            (:class:`~throttlr.BackendError`): ``"raise"`` (the default)
            propagates the error, ``"allow"`` admits the request (fail open),
            ``"deny"`` refuses it (fail closed). An admitted or refused request
            gets a result with ``degraded=True``, whose quota is unknown, and
            each absorbed failure is logged to the ``throttlr.failure`` logger.
        breaker: The :class:`~throttlr.CircuitBreaker` that stops calling a
            backend that keeps failing. Defaults to a fresh one for this
            limiter; share one between limiters that share a backend.
        hooks: Callables that observe every decision, for metrics and
            tracing; see :mod:`throttlr.hooks`. Each receives a
            :class:`~throttlr.LimitEvent` after every ``hit``, ``reserve``
            and reservation ``commit``.
        deny_cache: A :class:`~throttlr.DenyCache` that remembers denials
            until their ``retry_after`` and repeats them without calling the
            backend, so clients that are already blocked cost no round trip.
            Off by default.

    Note:
        A shadow limiter stores state exactly like an enforcing one, under the
        same keys. Counters therefore evolve as if the limit were enforced (a
        would-be denial charges nothing), and switching ``shadow`` off later
        keeps them. Give a shadow limiter its own ``prefix`` if it shares a
        backend with an enforcing limiter that checks the same keys and rates.

    Example:
        >>> import asyncio
        >>> limiter = Limiter()
        >>> result = asyncio.run(limiter.hit("user:42", "2/minute"))
        >>> result.allowed, result.remaining
        (True, 1)
    """

    __slots__ = (
        "_algorithm",
        "_backend",
        "_breaker",
        "_deny_cache",
        "_hooks",
        "_on_backend_error",
        "_prefix",
        "_shadow",
    )

    def __init__(
        self,
        backend: Backend | None = None,
        algorithm: Algorithm | None = None,
        *,
        prefix: str = "throttlr",
        shadow: bool = False,
        on_backend_error: FailurePolicy = "raise",
        breaker: CircuitBreaker | None = None,
        hooks: Iterable[Hook] = (),
        deny_cache: DenyCache | None = None,
    ) -> None:
        # Braces would break the Redis Cluster hash tag built in _storage_key.
        if not prefix or "{" in prefix or "}" in prefix:
            raise ValueError(f"prefix must be non-empty and contain no braces, got {prefix!r}")
        self._backend: Backend = backend if backend is not None else MemoryBackend()
        self._algorithm: Algorithm = algorithm if algorithm is not None else TokenBucket()
        if on_backend_error not in get_args(FailurePolicy):
            raise ValueError(
                f"on_backend_error must be 'allow', 'deny' or 'raise', got {on_backend_error!r}"
            )
        self._prefix = prefix
        self._shadow = shadow
        self._on_backend_error: FailurePolicy = on_backend_error
        self._breaker = breaker if breaker is not None else CircuitBreaker()
        self._hooks: tuple[Hook, ...] = tuple(hooks)
        self._deny_cache = deny_cache

    @property
    def backend(self) -> Backend:
        """The storage backend in use."""
        return self._backend

    @property
    def algorithm(self) -> Algorithm:
        """The algorithm in use."""
        return self._algorithm

    @property
    def prefix(self) -> str:
        """The namespace of this limiter's storage keys."""
        return self._prefix

    @property
    def shadow(self) -> bool:
        """Whether the limiter runs in shadow mode (counts, but never blocks)."""
        return self._shadow

    @property
    def on_backend_error(self) -> FailurePolicy:
        """What the limiter does when the backend fails."""
        return self._on_backend_error

    @property
    def breaker(self) -> CircuitBreaker:
        """The circuit breaker guarding the backend."""
        return self._breaker

    @property
    def deny_cache(self) -> DenyCache | None:
        """The deny-cache, if any."""
        return self._deny_cache

    @property
    def hooks(self) -> tuple[Hook, ...]:
        """The hooks that observe every decision."""
        return self._hooks

    # ------------------------------------------------------------------
    # Core API
    # ------------------------------------------------------------------
    async def hit(self, key: str, *rates: RateSpec, cost: int = 1) -> RateLimitResult:
        """Try to consume ``cost`` from every given rate, atomically.

        When several rates are given, the request is admitted only if *all* of
        them admit it, and capacity is consumed from all of them or from none.

        Args:
            key: Who is being limited: a user id, an IP address, an API key...
            *rates: One or more rate specifications (see :data:`RateSpec`).
            cost: How much this request consumes. Defaults to 1 (one request);
                use larger values for weighted limits such as LLM tokens.

        Returns:
            The combined decision. It never raises on denial; check
            ``result.allowed`` (or use :meth:`enforce`). In shadow mode
            ``allowed`` is the would-be verdict and ``result.shadow`` is true:
            a caller that blocks on ``allowed`` itself must check ``shadow`` too.
            If the backend failed and the failure policy decided, ``degraded``
            is true.

        Raises:
            BackendError: If the backend fails and ``on_backend_error`` is
                ``"raise"`` (:class:`~throttlr.CircuitOpenError` while the
                circuit breaker is open).
            TypeError: If ``key`` is not a string, a rate is neither a
                :class:`~throttlr.Rate`, a string nor an iterable of rates, or
                ``cost`` is not an int.
            ValueError: If ``key`` is empty or starts with ``}`` (which would
                break the Redis Cluster hash tag), no rates are given, or ``cost`` is
                not between 1 and the smallest rate limit (such a request could
                never be admitted, which is a programming error rather than a
                rate limit).
        """
        checks = self._checks(key, rates, cost)
        result, _ = await self._apply("hit", key, checks, cost)
        return result

    async def enforce(self, key: str, *rates: RateSpec, cost: int = 1) -> RateLimitResult:
        """Like :meth:`hit`, but raise when the request is denied.

        Raises:
            RateLimitExceeded: If the request is denied (also by the
                ``"deny"`` failure policy). The exception carries the result,
                including ``retry_after``. Never in shadow mode.
            BackendError: As for :meth:`hit`.
        """
        result = await self.hit(key, *rates, cost=cost)
        if not result.allowed and not result.shadow:
            raise RateLimitExceeded(result)
        return result

    async def peek(self, key: str, *rates: RateSpec, cost: int = 1) -> RateLimitResult:
        """Look at a limit without consuming anything.

        Use it to show a client its quota (a ``/quota`` endpoint, a usage
        page) or to skip work that would be denied anyway. Nothing is stored,
        and the hooks and the deny-cache are not involved.

        Args:
            key: Who is being limited.
            *rates: One or more rate specifications (see :data:`RateSpec`).
            cost: The cost of the request to judge. Defaults to 1.

        Returns:
            ``allowed`` and ``retry_after`` tell whether :meth:`hit` with this
            ``cost`` would be admitted right now, and if not, when it would.
            ``remaining`` and ``reset_after`` describe the quota as it is,
            *before* any charge: a fresh ``"10/minute"`` limit reports
            ``remaining=10``, where a ``hit`` would report 9. Of several
            rates, the binding one is reported, as for :meth:`hit`.

            The answer is only a snapshot: concurrent requests may change the
            quota right after it, so a ``hit`` is still needed to consume it.
            If the backend fails, ``on_backend_error`` applies as for
            :meth:`hit`.

        Raises:
            BackendError: As for :meth:`hit`.
            TypeError: For the same invalid arguments as :meth:`hit`.
            ValueError: For the same invalid arguments as :meth:`hit`.
        """
        checks = self._checks(key, rates, cost)
        try:
            outcome = await self._breaker.call(
                lambda: self._backend.peek(self._algorithm, checks, cost)
            )
        except BackendError as exc:
            if self._on_backend_error == "raise":
                raise
            return self._degraded(key, checks, exc)
        return self._combine(outcome.results)

    async def reset(self, key: str, *rates: RateSpec) -> None:
        """Forget what ``key`` has consumed of the given rates: they start over.

        Use it after a successful login (to clear failed attempts), when an
        operator lifts a block, or when a customer's plan changes. Only the
        state of these rates, with this limiter's algorithm and prefix, is
        deleted; the deny-cache forgets them too. To drop everything, use the
        backend's ``clear()``.

        Args:
            key: Who is being limited.
            *rates: The rates to reset, the same specifications given to
                :meth:`hit`.

        Raises:
            BackendError: If the backend fails, whatever ``on_backend_error``
                says: a reset that silently did nothing would be worse.
                :class:`~throttlr.CircuitOpenError` while the circuit
                breaker is open.
            TypeError: For the same invalid arguments as :meth:`hit`.
            ValueError: For the same invalid arguments as :meth:`hit`.
        """
        checks = self._checks(key, rates, 1)
        if self._deny_cache is not None:
            # Before the backend call: if that fails, a stale denial would
            # otherwise outlive the state it was copied from.
            self._deny_cache.forget(checks)
        keys = [check.key for check in checks]
        try:
            await self._breaker.call(lambda: self._backend.reset(keys))
        finally:
            if self._deny_cache is not None:
                # Again after it: a hit that ran while the reset was in
                # flight may have been denied by the old state.
                self._deny_cache.forget(checks)

    def reserve(self, key: str, *rates: RateSpec, cost: int) -> PendingReservation:
        """Charge an estimated cost now and correct it once the real cost is known.

        Use it when the cost is only known after the work, e.g. LLM tokens::

            async with limiter.reserve("team:7", "200000/minute", cost=4_000) as r:
                response = await llm.complete(prompt)
                await r.commit(response.usage.total_tokens)

        The estimate is charged like :meth:`hit` would (atomically across all
        rates), so concurrent requests see it immediately. ``commit(actual)``
        then refunds or charges the difference; see
        :class:`~throttlr.reservation.Reservation`.

        Args:
            key: Who is being limited.
            *rates: One or more rate specifications.
            cost: The estimated cost; the same bounds as for :meth:`hit`.

        Returns:
            Something to ``await`` (for a :class:`~throttlr.reservation.Reservation`
            that may be denied) or to use with ``async with`` (raises
            :class:`~throttlr.RateLimitExceeded` on denial, except in shadow
            mode, where the body runs and ``commit`` of a would-be denial
            charges nothing).

            If the backend fails, ``on_backend_error`` applies as for
            :meth:`hit`. A reservation admitted by the ``"allow"`` policy
            charged nothing, and its ``commit`` does nothing.

        Raises:
            TypeError: Immediately, for the same invalid arguments as :meth:`hit`.
            ValueError: Immediately, for the same invalid arguments as :meth:`hit`.
        """
        checks = self._checks(key, rates, cost)

        async def make() -> Reservation:
            result, charged_at = await self._apply("reserve", key, checks, cost)
            return Reservation(
                backend=self._backend,
                algorithm=self._algorithm,
                breaker=self._breaker,
                checks=checks,
                estimate=cost,
                result=result,
                charged_at=charged_at,
                combine=self._combine,
                hooks=self._hooks,
                key=key,
                deny_cache=self._deny_cache,
            )

        return PendingReservation(make)

    # ------------------------------------------------------------------
    # Decorator
    # ------------------------------------------------------------------
    def limit(
        self,
        *rates: RateSpec,
        key: str | Callable[..., str] | None = None,
        cost: int = 1,
    ) -> Callable[[Callable[P, Awaitable[R]]], Callable[P, Awaitable[R]]]:
        """Decorate an async function so that every call is rate limited.

        Args:
            *rates: Rate specifications, validated once at decoration time.
            key: How to identify the caller:

                * ``None``: one shared limit for all calls of the function,
                  keyed by its qualified name;
                * a string: a fixed key;
                * a callable: receives the *same arguments* as the decorated
                  function and returns the key, e.g.
                  ``key=lambda user_id, **_: f"user:{user_id}"``.
            cost: Cost of each call.

        Raises:
            TypeError: At decoration time, if the function is not ``async`` or
                ``key`` is neither a string nor callable.
            ValueError: At decoration time, if a fixed ``key``, a rate or the
                cost is invalid.
            RateLimitExceeded: At call time, if the limit is exceeded (never
                in shadow mode).

        Example:
            >>> limiter = Limiter()
            >>> @limiter.limit("5/minute", key=lambda email: f"login:{email}")
            ... async def send_login_code(email: str) -> None: ...
        """
        # Fail fast: a typo in a rate string should break at import time, not
        # on the first request in production.
        normalized = _normalize_rates(rates)
        _validate_cost(cost, normalized)
        if key is not None and not callable(key):
            _validate_key(key)

        def decorator(func: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
            if not inspect.iscoroutinefunction(func):
                raise TypeError(
                    f"@limit supports async functions only, got {func!r}; "
                    "wrap blocking code with asyncio.to_thread() if needed"
                )
            static_key = key if isinstance(key, str) else f"{func.__module__}.{func.__qualname__}"

            @functools.wraps(func)
            async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
                call_key = key(*args, **kwargs) if callable(key) else static_key
                await self.enforce(call_key, normalized, cost=cost)
                return await func(*args, **kwargs)

            return wrapper

        return decorator

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------
    def _checks(self, key: str, rates: Sequence[RateSpec], cost: int) -> list[Check]:
        """Validate the arguments of a call and build its checks."""
        _validate_key(key)
        normalized = _normalize_rates(rates)
        _validate_cost(cost, normalized)
        return [Check(self._storage_key(key, rate), rate) for rate in normalized]

    async def _apply(
        self, operation: Operation, key: str, checks: Sequence[Check], cost: int
    ) -> tuple[RateLimitResult, float]:
        """Charge ``cost`` through the breaker; apply the failure policy if needed.

        Returns the result and the backend time of the charge (``0.0`` for a
        degraded result, which charged nothing). Reports the operation to the
        hooks, also when it raises.
        """
        if self._deny_cache is not None:
            cached = self._deny_cache.lookup(checks, cost)
            if cached is not None:
                if self._shadow:
                    cached = dataclasses.replace(cached, shadow=True)
                if self._hooks:
                    self._report(operation, key, checks, cost, cached, None, 0.0, cached=True)
                self._log_shadow_denial(key, cached)
                return cached, 0.0
        token = self._deny_cache.token() if self._deny_cache is not None else 0
        timer = _Timer() if self._hooks else None
        try:
            outcome = await self._breaker.call(
                lambda: (
                    self._backend.apply(self._algorithm, checks, cost)
                    if timer is None
                    else timer.measure(self._backend.apply(self._algorithm, checks, cost))
                )
            )
        except BackendError as exc:
            if self._on_backend_error == "raise":
                if timer is not None:
                    self._report(operation, key, checks, cost, None, exc, timer.elapsed)
                raise
            result = self._degraded(key, checks, exc)
            charged_at = 0.0
            error: BackendError | None = exc
        else:
            result = self._combine(outcome.results)
            charged_at = outcome.now
            error = None
            if self._deny_cache is not None and not result.allowed:
                self._deny_cache.store(checks, outcome.results, cost, token)
        if timer is not None:
            self._report(operation, key, checks, cost, result, error, timer.elapsed)
        self._log_shadow_denial(key, result)
        return result, charged_at

    def _report(
        self,
        operation: Operation,
        key: str,
        checks: Sequence[Check],
        cost: int,
        result: RateLimitResult | None,
        error: BackendError | None,
        duration: float,
        *,
        cached: bool = False,
    ) -> None:
        """Send one :class:`LimitEvent` to the hooks."""
        emit(
            self._hooks,
            LimitEvent(
                operation=operation,
                key=key,
                rates=tuple(check.rate for check in checks),
                cost=cost,
                result=result,
                error=error,
                duration=duration,
                cached=cached,
            ),
        )

    def _degraded(self, key: str, checks: Sequence[Check], exc: BackendError) -> RateLimitResult:
        """The decision of the failure policy, for a backend that failed with ``exc``."""
        allowed = self._on_backend_error == "allow"
        # One message per real failure. Calls short-circuited by the open
        # breaker stay silent: the breaker logged the outage when it opened.
        if not isinstance(exc, CircuitOpenError):
            failure_logger.warning(
                "backend failed, failing %s for key=%r: %s",
                "open" if allowed else "closed",
                key,
                exc,
                exc_info=exc,
            )
        rate = min((check.rate for check in checks), key=lambda r: r.limit)
        return RateLimitResult(
            allowed=allowed,
            limit=rate.limit,
            remaining=0,
            reset_after=0.0,
            retry_after=0.0 if allowed else self._breaker.retry_after,
            shadow=self._shadow,
            degraded=True,
            rate=rate,
        )

    def _combine(self, results: Sequence[RateLimitResult]) -> RateLimitResult:
        """Merge per-rate results and mark them as shadow results if needed."""
        result = _combine(results)
        return dataclasses.replace(result, shadow=True) if self._shadow else result

    @staticmethod
    def _log_shadow_denial(key: str, result: RateLimitResult) -> None:
        """Record a request that a shadow limiter let through but would have denied."""
        if result.shadow and not result.allowed:
            shadow_logger.warning(
                "shadow mode: would deny key=%r rate=%s retry_after=%.3fs",
                key,
                result.rate,
                result.retry_after,
            )

    def _storage_key(self, key: str, rate: Rate) -> str:
        """Build the backend key for one (key, rate) pair.

        Layout: ``<prefix>:{<key>}:<algorithm>:<rate>``. The braces form a
        Redis Cluster *hash tag*: only the part inside them is hashed, so all
        rates of one key land in the same slot and a compound limit can be
        checked by a single atomic script. The algorithm name keeps state of
        different algorithms from being misread after a configuration change.
        """
        return f"{self._prefix}:{{{key}}}:{self._algorithm.name}:{_rate_label(rate)}"

    def __repr__(self) -> str:
        return (
            f"Limiter(backend={self._backend!r}, algorithm={self._algorithm!r}, "
            f"prefix={self._prefix!r}, shadow={self._shadow!r}, "
            f"on_backend_error={self._on_backend_error!r})"
        )


class _Timer:
    """Measures the time spent awaiting the backend, for :class:`LimitEvent`."""

    __slots__ = ("elapsed",)

    def __init__(self) -> None:
        self.elapsed = 0.0

    async def measure(self, call: Awaitable[R]) -> R:
        """Await ``call`` and add the time it took to :attr:`elapsed`."""
        start = time.perf_counter()
        try:
            return await call
        finally:
            self.elapsed += time.perf_counter() - start


# Applications pass the same few rate strings on every request; parsing them
# was the largest single cost of a hit on the memory backend. Rates are frozen,
# so sharing the parsed tuples is safe. Errors are not cached (lru_cache only
# stores return values), so a bad string raises every time.
_parse_cached = functools.lru_cache(maxsize=1024)(Rate.parse_many)
_rate_label = functools.lru_cache(maxsize=1024)(Rate.__str__)


def _normalize_rates(specs: Sequence[RateSpec]) -> tuple[Rate, ...]:
    """Flatten rate specifications into a tuple of unique rates, keeping order.

    Duplicates are removed because two identical rates would map to the same
    storage key, and a backend would then evaluate one key twice.
    """
    rates: list[Rate] = []
    for spec in specs:
        if isinstance(spec, Rate):
            rates.append(spec)
        elif isinstance(spec, str):
            rates.extend(_parse_cached(spec))
        else:
            try:
                items = iter(spec)
            except TypeError:
                # e.g. hit("user:42", 10): a limit without its period.
                raise TypeError(
                    "expected a Rate, a rate string such as '10/minute' or an iterable "
                    f"of Rate, got {type(spec).__name__}"
                ) from None
            for item in items:
                if not isinstance(item, Rate):
                    raise TypeError(f"expected Rate, got {type(item).__name__}")
                rates.append(item)
    if not rates:
        raise ValueError("at least one rate is required")
    return tuple(dict.fromkeys(rates))


def _validate_key(key: str) -> None:
    """Reject keys that no backend could store correctly."""
    if not isinstance(key, str):
        # Without this, an int user id fails deep inside with
        # "'int' object is not subscriptable".
        raise TypeError(f"key must be a str, got {type(key).__name__}")
    if not key:
        raise ValueError("key must be a non-empty string")
    if key[0] == "}":
        # "<prefix>:{}..." would be an empty hash tag: Redis Cluster would
        # hash each storage key whole, scattering the rates of one call
        # over several slots.
        raise ValueError(f"key must not start with '}}', got {key!r}")


def _validate_cost(cost: int, rates: Sequence[Rate]) -> None:
    """Reject costs that are invalid or could never be admitted."""
    if isinstance(cost, bool) or not isinstance(cost, int):
        raise TypeError(f"cost must be an int, got {type(cost).__name__}")
    if cost < 1:
        raise ValueError(f"cost must be >= 1, got {cost}")
    smallest = min(rate.limit for rate in rates)
    if cost > smallest:
        raise ValueError(
            f"cost {cost} exceeds the smallest limit ({smallest}); the request could never pass"
        )


def _request_cost_ok(cost: int, rates: Sequence[Rate]) -> bool:
    """Whether a cost computed from a client request is within ``1..smallest limit``.

    The HTTP integrations call this before ``hit()`` so that a client-controlled
    cost it cannot satisfy becomes a ``400`` instead of the ``ValueError`` of
    :func:`_validate_cost` (a ``500``). A non-int is still a ``TypeError``: the
    cost function is buggy, not the client.
    """
    try:
        _validate_cost(cost, rates)
    except ValueError:
        return False
    return True


def _combine(results: Sequence[RateLimitResult]) -> RateLimitResult:
    """Merge per-rate results into the single result returned to the caller.

    The *binding* rate is reported, because that is what a client needs to act on:

    * if any rate denied the request: the denying rate with the longest
      ``retry_after`` (waiting less than that would be pointless);
    * otherwise: the rate with the fewest units remaining, i.e. the one
      that will run out first.
    """
    if len(results) == 1:
        return results[0]
    denied = [r for r in results if not r.allowed]
    if denied:
        return max(denied, key=lambda r: r.retry_after)
    return min(results, key=lambda r: (r.remaining, -r.reset_after))
