# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and the project adheres to [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- `Rate` value object with a human-friendly parser (`"10/s"`, `"100 per 5 minutes"`)
  and compound definitions (`Rate.parse_many("10/s; 1000/day")`).
- `Clock` protocol with `MonotonicClock` and `ManualClock` for deterministic tests.
- `RateLimitResult` with validated invariants, modelled after the IETF RateLimit headers.
- Exception hierarchy rooted at `ThrottlrError`.
- Project tooling: uv, hatchling, ruff, mypy (strict), pytest + hypothesis, GitHub Actions.
