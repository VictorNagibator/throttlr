# Testing

Rate limits are about time, and tests that sleep are slow and flaky. throttlr
never reads the clock behind your back: the memory backend takes a
[`Clock`][throttlr.Clock], and a [`ManualClock`][throttlr.ManualClock] only
moves when the test says so.

```python
from throttlr import Limiter, ManualClock
from throttlr.backends import MemoryBackend


async def test_login_is_throttled() -> None:
    clock = ManualClock()
    limiter = Limiter(MemoryBackend(clock=clock))

    for _ in range(5):
        assert (await limiter.hit("login:ann@example.com", "5/minute")).allowed

    denied = await limiter.hit("login:ann@example.com", "5/minute")
    assert not denied.allowed
    assert denied.retry_after == 12.0  # one token back every 60 / 5 seconds

    clock.advance(12)  # no sleep(): the test runs in microseconds
    assert (await limiter.hit("login:ann@example.com", "5/minute")).allowed
```

The decisions are exact, so tests can assert exact numbers.

## Testing your own code

Build the limiter where your application can take it as a dependency, and
give tests their own:

```python
import pytest
from throttlr import Limiter, ManualClock
from throttlr.backends import MemoryBackend


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def limiter(clock: ManualClock) -> Limiter:
    return Limiter(MemoryBackend(clock=clock))
```

With FastAPI, override the dependency that provides the limiter, or create the
app in a factory that takes one.

## Against Redis

`RedisBackend` also accepts a clock, which replaces the Redis server time. It
makes Redis decisions reproducible, which throttlr's own parity tests rely on.
Never set it in production: server time is what protects against clock skew
between hosts.

```python
backend = RedisBackend.from_url(url, clock=clock)
```

Call `await backend.clear()` between tests to start from empty counters.
