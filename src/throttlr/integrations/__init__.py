"""Web framework integrations.

* :mod:`throttlr.integrations.fastapi`: per-route ``Depends(RateLimit(...))``.
* :mod:`throttlr.integrations.starlette`: ASGI middleware for a global limit,
  plus the key functions shared by both.

Both require the ``fastapi`` (or ``starlette``) extra.
"""
