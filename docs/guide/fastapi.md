# FastAPI and Starlette

Install the extra: `pip install "throttlr[fastapi]"` (or `throttlr[starlette]`;
both pull in Starlette only).

There are two building blocks:

- [`RateLimit`][throttlr.integrations.fastapi.RateLimit], a FastAPI
  dependency, for limits on specific routes;
- [`RateLimitMiddleware`][throttlr.integrations.starlette.RateLimitMiddleware],
  a pure ASGI middleware, for one limit on every request. It works with any
  ASGI app, Starlette or FastAPI.

```python
from fastapi import Depends, FastAPI
from throttlr import Limiter, RateLimitResult
from throttlr.integrations.fastapi import RateLimit, by_header
from throttlr.integrations.starlette import RateLimitMiddleware

app = FastAPI()
limiter = Limiter()

# A global safety net for every route, except health checks.
app.add_middleware(
    RateLimitMiddleware,
    limiter=limiter,
    rates="300/minute",
    exempt=lambda request: request.url.path == "/health",
)


# Per route, per client IP (the default key).
@app.get("/search", dependencies=[Depends(RateLimit(limiter, "30/minute"))])
async def search(q: str) -> list[str]: ...


# A compound limit per API key; the endpoint receives the decision.
@app.post("/v1/generate")
async def generate(
    quota: RateLimitResult = Depends(
        RateLimit(limiter, "10/minute; 1000/day", key=by_header("X-API-Key"))
    ),
) -> dict[str, int]:
    return {"remaining": quota.remaining}
```

A complete runnable service is in
[`examples/fastapi_app.py`](https://github.com/VictorNagibator/throttlr/blob/main/examples/fastapi_app.py).

## Responses

Denied requests get `429 Too Many Requests` with `Retry-After`. All responses
carry the headers of the IETF draft
[RateLimit header fields for HTTP](https://datatracker.ietf.org/doc/draft-ietf-httpapi-ratelimit-headers/),
which name every policy and the binding one:

```http
HTTP/1.1 429 Too Many Requests
RateLimit-Policy: "10/m";q=10;w=60, "1000/d";q=1000;w=86400
RateLimit: "10/m";r=0;t=42
Retry-After: 42
```

`RateLimit-Policy` lists every rate that applies. `RateLimit` reports the
remaining units (`r`) and the seconds until reset (`t`) of the binding rate.
Pass `headers="legacy"` for the `X-RateLimit-Limit`, `X-RateLimit-Remaining`
and `X-RateLimit-Reset` trio many public APIs use, or `headers=None` for
`Retry-After` only.

When a route dependency and the middleware both apply, the more specific
dependency sets the headers.

!!! note "Endpoints that return a `Response`"
    The dependency adds headers to FastAPI's temporary response, which FastAPI
    merges into the final one *unless the endpoint returns a `Response` object
    itself*. Use the middleware if such endpoints need headers too.

## Keys: who is limited

A key function takes the Starlette `Request` and returns the key, either
directly or as an awaitable.

[`by_ip`][throttlr.integrations.starlette.by_ip] (the default) keys by the
address of the direct peer, and IPv6 clients by their `/64` network: one
subscriber usually holds a whole `/64` and could otherwise switch to a fresh
address, and a fresh quota, on every request.
[`by_network`][throttlr.integrations.starlette.by_network] picks other prefix
lengths, e.g. `key=by_network(ipv6_prefix=56)`.

The address is the one of the direct peer. Behind a reverse proxy or a load balancer, that is
the proxy, and all clients would share one limit. Configure your ASGI server
to trust the proxy (`uvicorn --proxy-headers --forwarded-allow-ips=...`)
rather than reading `X-Forwarded-For` yourself: clients can forge that header
whenever the proxy is not the only way in. If the server reports no client
address at all (an app on a Unix socket without trusted proxy headers), every
request gets the key `ip:unknown` and all of them share one limit; throttlr
logs a warning about it once.

[`by_header`][throttlr.integrations.starlette.by_header] keys by a header,
typically an API key. The value is **hashed** before it becomes part of a
storage key, since keys are visible to anyone who can list Redis keys, and API
keys are secrets. Requests without the header fall back to `by_ip`.

!!! warning "`by_header` trusts the header"
    The limit does not know which API keys exist. If unknown keys reach it, a
    client can send a random one with every request and get a fresh quota each
    time. Reject unknown keys before the limit (in a gateway or an outer
    middleware), or add a second limit by IP, such as the global middleware
    above.

Your own function works the same way:

```python
async def by_user(request: Request) -> str:
    user = await authenticate(request)
    return f"user:{user.id}"


RateLimit(limiter, "100/minute", key=by_user)
```

## Per-route counters

By default every route using `RateLimit` has its own counter, keyed by the
method and the path **template**: `GET /users/{id}`, so all users share one
route limit rather than one per URL. Pass `per_route=False` to share one
counter between every route that uses the same rates. `HEAD` requests count as
`GET`.

The template includes the prefix given to `include_router`, at any nesting
depth, so `/users/{id}` and `/orders/{id}` never share a counter. Routes of a
mounted application (`app.mount(...)`) are told apart by the name of their
handler: the same handler mounted at two paths has one counter. A deployment
`root_path` (a proxy prefix) is not part of the key.

## Cost from the request

`cost` is a number or a function of the request, sync or async. For example,
to charge an LLM endpoint by the tokens it may generate:

```python
async def requested_tokens(request: Request) -> int:
    body = await request.json()
    return min(int(body.get("max_tokens", 1_000)), 4_000)


RateLimit(limiter, "200000/minute", key=by_header("X-API-Key"), cost=requested_tokens)
```

If the function returns an int below 1 or above the smallest limit, the
request could never be admitted. Because the value usually comes from the
client (`?max_tokens=999999999`), the dependency and the middleware answer
`400` with `{"detail": "Invalid request cost"}` instead of failing with a
`500`. Nothing is consumed and no quota headers or `Retry-After` are sent. A
non-int return value is still a `TypeError`: that is a bug in your function.
In [shadow mode](shadow-mode.md) the request passes untouched and is not
counted; the dependency then returns a would-be denial (`allowed=False`,
`remaining=0`). Validate the same parameter in your endpoint
(`Query(ge=1, le=...)`) so it never reaches `limiter.reserve()` out of range.

To charge the real token count once the response is known, use a
[reservation](reservations.md) inside the endpoint instead.

## Shadow mode and failures

With a [shadow](shadow-mode.md) limiter, the dependency and the middleware
let every request through and add no headers; an endpoint still receives the
would-be decision. With a [failure policy](failures.md), a degraded decision
gets no quota headers, and a degraded denial is a `429` like any other.

## Why a raw ASGI middleware

`RateLimitMiddleware` is written against raw ASGI rather than Starlette's
`BaseHTTPMiddleware`, which buffers in ways that break streaming responses and
context variables. Streaming LLM responses pass through untouched.
