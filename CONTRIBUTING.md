# Contributing

Thanks for considering a contribution! This guide keeps the codebase consistent.

## Setup

```bash
uv sync
uv run pre-commit install
```

## Before opening a PR

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run pytest --cov
```

CI runs the same commands on Python 3.10–3.14.

## Conventions

### Commits: [Conventional Commits](https://www.conventionalcommits.org/)

```
<type>(<optional scope>): <imperative summary, lower case, no period>
```

Types: `feat`, `fix`, `perf`, `refactor`, `test`, `docs`, `build`, `ci`, `chore`.
Scopes in use: `core`, `memory`, `redis`, `fastapi`, `starlette`, `algorithms`.
Breaking changes: add `!` after the type and a `BREAKING CHANGE:` footer.

Examples:

```
feat(algorithms): add GCRA implementation
fix(redis): use server time in token bucket script
docs: explain fail-open vs fail-closed
```

### Code

- Every public module, class and function has a Google-style docstring
  (enforced by ruff `D` rules). Explain *why*, not just *what*.
- Comments inside functions explain non-obvious decisions: invariants,
  concurrency concerns, float edge cases. Do not narrate the obvious.
- `mypy --strict` must pass; no `Any` in public signatures.
- New behaviour comes with tests. Time-dependent code uses `ManualClock`,
  never `sleep()`.
- Significant design decisions are recorded in `docs/design.md`.
