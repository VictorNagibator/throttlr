# Contributing

Thanks for considering a contribution! This guide keeps the codebase consistent.

Found a security problem? Do not open an issue: see [SECURITY.md](SECURITY.md).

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

## Documentation

The site in `docs/` is built with [Zensical](https://zensical.org/), the
successor of Material for MkDocs, from `mkdocs.yml`; the API reference is
generated from docstrings by mkdocstrings. Zensical needs Python 3.11 or newer.

```bash
uv run zensical serve           # live preview at http://127.0.0.1:8000
uv run zensical build --strict  # what CI runs: broken links fail the build
```

Docstrings may use reST cross-references (``:class:`~throttlr.Limiter` ``),
``::`` literal blocks and ``.. code-block::``: `docs/_ext/griffe_rest.py`
turns them into Markdown for the site. A new public object needs a `:::` entry
on one of the pages in `docs/reference/`. Pushes to `main` deploy the site to
GitHub Pages.

## Conventions

### Commits: [Conventional Commits](https://www.conventionalcommits.org/)

```
<type>(<optional scope>): <imperative summary, lower case, no period>
```

Types: `feat`, `fix`, `perf`, `refactor`, `test`, `docs`, `build`, `ci`, `chore`.
Scopes in use: `core`, `memory`, `redis`, `fastapi`, `starlette`, `algorithms`.
Breaking changes: add `!` after the type and a `BREAKING CHANGE:` footer.

Keep commits small: one commit per change, together with its tests and docs. Do
not bundle unrelated edits, and split a large change into a series of small
commits, each of which passes the checks.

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
