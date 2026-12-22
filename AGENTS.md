# AGENTS.md

This file provides guidance to AI coding agents working with code in this repository.

throttlr is an async-first, distributed rate limiting library (in-memory and Redis backends, FastAPI/Starlette/Flask/Django integrations). Alpha, Python 3.10+, zero required runtime dependencies.

## Commands

```bash
uv sync                                      # all dev dependencies
uv run ruff check . && uv run ruff format .  # CI uses `ruff format --check .`
uv run mypy                                  # strict; covers src, tests, examples, benchmarks, docs/_ext
uv run pytest --cov                          # includes doctests in src/; coverage must stay >= 90%
uv run pytest tests/unit/test_limiter.py -k name   # a single file / test
uv run zensical build --strict               # docs site (Python 3.11+); broken links fail. `serve` for preview
uv run python benchmarks/bench.py [--redis URL]    # flushes the given Redis database
```

Ruff also formats the Python code blocks in Markdown files, so run it after editing docs.

### Integration tests

`tests/integration` needs Redis: either a server at `THROTTLR_REDIS_URL` or Docker (testcontainers; image set by `THROTTLR_REDIS_IMAGE`). The tests flush that database. Cluster tests need `THROTTLR_REDIS_CLUSTER_URL`; the `redis-cluster` job in `.github/workflows/ci.yml` shows how to start one.

Without Redis these tests **skip silently**, so a green local run says nothing about Lua or `RedisBackend` changes; check the skip count. CI sets `THROTTLR_REQUIRE_REDIS=1` to fail instead. Without Docker, pytest may also end with a `PytestUnraisableExceptionWarning` traceback about a socket after all tests have passed.

## Architecture

`docs/design.md` records the reason for each decision (D1-D24). Read the relevant entry before changing behaviour, and append one for a new significant decision in the same PR.

**Request path.** `Limiter` (`limiter.py`) validates the arguments, turns each rate into a `Check(storage_key, rate)`, then goes deny-cache → circuit breaker → `Backend.apply` → `_combine` (reports the binding rate) → hooks. `on_backend_error` handles `BackendError` only; any other exception propagates as a bug.

**Algorithms vs backends** (both `typing.Protocol`s):

- An algorithm (`algorithms/`) is a pure, stateless transition over a flat tuple of floats: `evaluate` decides a hit, `adjust` corrects an earlier charge (reservation commits and refunds). No I/O, clock or locks.
- A backend (`backends/`) applies transitions atomically and all-or-nothing: evaluate every rate first, write only if all admit.

**Every algorithm exists twice.** The Python version is the reference, and `backends/lua/<algorithm>.lua` mirrors it line by line. `RedisBackend` concatenates that file with `_main.lua`, the shared driver that does state I/O, the hit/adjust/peek modes and packed-double encoding. Any change to an algorithm must be made in both; `tests/integration/test_redis_parity.py` replays random traffic through both and compares decisions. A new algorithm also needs an entry in `_SCRIPTS` (`backends/redis.py`) and in the `ALGORITHMS` lists / parametrizations of the tests.

**Invariants that are easy to break:**

- Storage keys are `<prefix>:{<key>}:<algorithm>:<rate>`. The hash tag keeps a compound limit in one Redis Cluster slot. Changing an algorithm's `name` or the layout orphans stored state.
- Redis uses server time (`TIME`), counted from a 2025 epoch. `RedisBackend(clock=...)` is for tests only. `Outcome.now` is backend time, which reservations pass back as `charged_at`.
- The deny-cache relies on `retry_after` being tight: no algorithm may admit a request of the same cost earlier.
- Shadow and degraded results keep the real verdict in `allowed`. Code that blocks must also check `shadow`, and HTTP integrations send no quota headers for either kind.

**Sync API.** `SyncLimiter` (`sync.py`) drives the async `Limiter` rather than reimplementing it: inline for exactly `MemoryBackend`, otherwise on an event loop in a background thread. `MemoryBackend` methods must therefore never actually suspend. Flask and Django integrations take a `SyncLimiter`; Starlette and FastAPI take a `Limiter`. All share `_http.py` (what a decision means over HTTP), `headers.py` and `_ip.py`.

**Optional dependencies.** The core must import without any extra installed: `RedisBackend` is loaded lazily in `backends/__init__.py`, and integrations are never imported from `throttlr/__init__.py`.

## Conventions

- Keep commits small: one commit per change, with its tests and docs. Never bundle unrelated edits into one commit, and split a large change into a series of small commits, each of which passes the checks.
- Conventional Commits, enforced by a `commit-msg` hook (types in `scripts/check_commit_msg.py`). Scopes in use: `core`, `memory`, `redis`, `fastapi`, `starlette`, `algorithms`.
- Google-style docstrings on every public object (ruff `D`), explaining *why*. They may use reST roles, which `docs/_ext/griffe_rest.py` converts for the site. New public objects need a `:::` entry in `docs/reference/`.
- Time-dependent tests use `ManualClock`, never `sleep()`. Pytest turns warnings into errors.
- User-visible changes get a `CHANGELOG.md` entry under `[Unreleased]`.

## Releases

Pushing a `vX.Y.Z` tag runs `.github/workflows/release.yml`, which runs the whole CI, publishes to PyPI (irreversible) and creates the GitHub release. The tag must match `__version__` in `src/throttlr/__init__.py`, the only place the version is set, and `CHANGELOG.md` must have a `## [X.Y.Z]` section, which becomes the release notes.
