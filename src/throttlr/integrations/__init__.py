"""Web framework integrations.

* :mod:`throttlr.integrations.fastapi`: per-route ``Depends(RateLimit(...))``.
* :mod:`throttlr.integrations.starlette`: ASGI middleware for a global limit,
  plus the key functions shared by both.
* :mod:`throttlr.integrations.flask`: a view decorator and an extension.
* :mod:`throttlr.integrations.django`: a view decorator and a middleware.

Each requires its extra (``fastapi``, ``starlette``, ``flask`` or ``django``).
The Flask and Django integrations take a :class:`~throttlr.sync.SyncLimiter`.
"""
