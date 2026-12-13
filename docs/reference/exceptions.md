# Exceptions

All exceptions derive from `ThrottlrError`, so one `except ThrottlrError`
catches everything the library raises on purpose.

::: throttlr.ThrottlrError

::: throttlr.RateLimitExceeded

::: throttlr.RateParseError

::: throttlr.BackendError

::: throttlr.CircuitOpenError
