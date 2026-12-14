## What and why

<!-- What does this change, and what problem does it solve? Link the issue if there is one. -->

## Checklist

- [ ] `uv run ruff check . && uv run ruff format --check .`, `uv run mypy` and `uv run pytest` pass
- [ ] Tests cover the change (Redis behaviour in `tests/integration/`, which CI runs)
- [ ] Public API changes have docstrings, and new objects are listed in `docs/reference/`
- [ ] `CHANGELOG.md` has an entry under `[Unreleased]` for user-visible changes
- [ ] Commit messages follow [Conventional Commits](https://github.com/VictorNagibator/throttlr/blob/main/CONTRIBUTING.md#commits-conventional-commits)
