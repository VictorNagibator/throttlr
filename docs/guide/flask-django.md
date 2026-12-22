# Flask and Django

Both integrations take a [`SyncLimiter`](sync.md). Denied requests get a `429`
JSON response, `{"detail": "Too Many Requests"}`, with `Retry-After`.
Admitted requests get the [rate limit headers](fastapi.md#responses),
and the view can read the decision. The key functions are the same as for
[FastAPI](fastapi.md#keys-who-is-limited): `by_ip` (the default, which keys
IPv6 clients by their `/64`), `by_network` and `by_header` (which
[trusts the header](fastapi.md#keys-who-is-limited): add a limit by IP if unknown
API keys can reach it). In shadow mode, every request goes through without headers.

## Cost from the request

`cost` may be a function of the request. If it returns an int below 1 or above
the smallest limit (typically a client-controlled value), the request gets a
`400` with `{"detail": "Invalid request cost"}`: nothing is consumed, and no
quota headers or `Retry-After` are sent. `flask.g.rate_limit` and Django's
`request.rate_limit` are `None` in that case. A non-int return value is still
a `TypeError`. In shadow mode the request passes untouched and is not counted
(`rate_limit` is `None` too).

## Flask

Install the extra: `pip install "throttlr[flask]"`.

```python
from flask import Flask, g, request
from throttlr import Limiter, SyncLimiter
from throttlr.integrations.flask import RateLimit, RateLimitExtension, by_header

app = Flask(__name__)
limiter = SyncLimiter(Limiter())

# One limit for every request, except health checks.
RateLimitExtension(
    app,
    limiter=limiter,
    rates="300/minute",
    exempt=lambda: request.path == "/health",
)


# A stricter limit on one view. Put it below @app.route.
@app.post("/v1/generate")
@RateLimit(limiter, "10/minute; 500/day", key=by_header("X-API-Key"))
def generate() -> dict[str, int]:
    return {"remaining_today": g.rate_limit.remaining}
```

[`RateLimit`][throttlr.integrations.flask.RateLimit] gives each view its own
counter, keyed by method and URL rule (`GET /users/<int:id>`), unless
`per_route=False`. [`RateLimitExtension`][throttlr.integrations.flask.RateLimitExtension]
also supports application factories: create it without an app and call
`init_app(app)` later. `HEAD` requests count as `GET`. When both apply to a request, the view's limit sets the
headers.

Behind a reverse proxy, `request.remote_addr` is the proxy's address. Wrap
the app in Werkzeug's `ProxyFix`, with the number of proxies you trust.

## Django

Install the extra: `pip install "throttlr[django]"`.

```python
# myproject/limits.py
from throttlr import Limiter, SyncLimiter
from throttlr.backends import RedisBackend

limiter = SyncLimiter(Limiter(RedisBackend.from_url("redis://localhost:6379/0")))


def is_health_check(request) -> bool:
    return request.path == "/health/"
```

A limit on a view, with [`rate_limit`][throttlr.integrations.django.rate_limit]:

```python
from django.http import JsonResponse
from throttlr.integrations.django import by_header, rate_limit

from myproject.limits import limiter


@rate_limit(limiter, "10/minute; 500/day", key=by_header("X-API-Key"))
def generate(request):
    return JsonResponse({"remaining_today": request.rate_limit.remaining})
```

Each view has its own counter, keyed by method and URL pattern
(`GET users/<int:pk>/`), unless `per_route=False`. `HEAD` requests count as
`GET`, and all non-standard methods share one counter. A Django view accepts
every method unless told otherwise, and each standard one has its own counter,
so restrict the view with `@require_GET` or `@require_http_methods`, placed
above `@rate_limit`. Async views work too: the
limiter is called in a worker thread, so the event loop is not blocked.

One limit for every request, with
[`RateLimitMiddleware`][throttlr.integrations.django.RateLimitMiddleware]:

```python
# settings.py
MIDDLEWARE = [
    # ...
    "throttlr.integrations.django.RateLimitMiddleware",
]

THROTTLR = {
    "LIMITER": "myproject.limits.limiter",  # an object or its dotted path
    "RATES": "300/minute",
    "KEY": "throttlr.integrations.django.by_ip",  # optional, the default
    "EXEMPT": "myproject.limits.is_health_check",  # optional
}
```

The settings are read when Django creates the middleware, so a mistake
raises `ImproperlyConfigured` at startup.

Behind a reverse proxy, `REMOTE_ADDR` is the proxy's address. Set it from the
proxy's header only for proxies you trust (in the server, or in a middleware
placed before this one), because clients can forge `X-Forwarded-For`.
