r"""A small FastAPI service showing throttlr's main features.

Run it (memory backend):

    uv run --with uvicorn uvicorn examples.fastapi_app:app --reload

Or share limits between workers through Redis:

    REDIS_URL=redis://localhost:6379/0 uv run --with uvicorn \
        uvicorn examples.fastapi_app:app --workers 4

Then try:

    curl -i localhost:8000/search?q=cats                      # per-route limit
    curl -i -H "X-API-Key: demo" localhost:8000/v1/generate   # compound limit
    curl -i "localhost:8000/v1/complete?max_tokens=4000"      # token budget
    curl -i "localhost:8000/v1/chat?max_tokens=4000"          # reservation
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response

from throttlr import Limiter, RateLimitExceeded, RateLimitResult
from throttlr.backends import Backend, MemoryBackend
from throttlr.headers import rate_limit_headers
from throttlr.integrations.fastapi import RateLimit, by_header
from throttlr.integrations.starlette import RateLimitMiddleware

# --- Backend: Redis when configured, otherwise in-process ---------------------
redis_backend = None
if redis_url := os.environ.get("REDIS_URL"):
    from throttlr.backends import RedisBackend

    redis_backend = RedisBackend.from_url(redis_url)

backend: Backend = redis_backend or MemoryBackend()
limiter = Limiter(backend)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Close the Redis connection pool on shutdown."""
    yield
    if redis_backend is not None:
        await redis_backend.aclose()


app = FastAPI(title="throttlr demo", lifespan=lifespan)

# --- 1. A global safety net for every route, except health checks -------------
app.add_middleware(
    RateLimitMiddleware,
    limiter=limiter,
    rates="300/minute",
    exempt=lambda request: request.url.path == "/health",
)


@app.get("/health")
async def health() -> dict[str, str]:
    """Liveness probe, exempt from rate limiting."""
    return {"status": "ok"}


# --- 2. A stricter per-route limit, keyed by client IP --------------------------
@app.get("/search", dependencies=[Depends(RateLimit(limiter, "30/minute"))])
async def search(q: str) -> dict[str, list[str]]:
    """Search, limited to 30 requests per minute per client IP."""
    return {"results": [f"{q} #{i}" for i in range(3)]}


# --- 3. A compound limit per API key: short bursts AND a daily cap --------------
# A request rejected by the daily cap does not consume burst capacity.
generate_limit = RateLimit(limiter, "10/minute; 1000/day", key=by_header("X-API-Key"))


@app.post("/v1/generate")
async def generate(quota: RateLimitResult = Depends(generate_limit)) -> dict[str, object]:  # noqa: B008
    """Generate text, limited per API key: 10 per minute and 1000 per day."""
    return {"text": "Once upon a time...", "remaining": quota.remaining}


# --- 4. A token budget: cost depends on the request -----------------------------
def requested_tokens(request: Request) -> int:
    """Charge each request by the number of tokens it asks for."""
    try:
        return int(request.query_params.get("max_tokens", "256"))
    except ValueError:
        return 0  # not a number: RateLimit answers 400


@app.get(
    "/v1/complete",
    dependencies=[Depends(RateLimit(limiter, "100000/minute", cost=requested_tokens))],
)
async def complete(max_tokens: int = Query(256, ge=1, le=100_000)) -> dict[str, int]:
    """Complete a prompt within a budget of 100k tokens per minute per client."""
    return {"tokens_reserved": max_tokens}


# --- 5. A reservation: charge an estimate, then the tokens actually used ---------
async def fake_llm(max_tokens: int) -> int:
    """Stand-in for an LLM call; returns the tokens it really used."""
    return max_tokens // 4


@app.get("/v1/chat")
async def chat(
    request: Request,
    response: Response,
    max_tokens: int = Query(256, ge=1, le=100_000),  # reserve() rejects costs over the limit
) -> dict[str, int]:
    """Charge ``max_tokens`` up front, then refund what the model did not use."""
    client = request.client.host if request.client else "unknown"
    try:
        async with limiter.reserve(f"chat:{client}", "100000/minute", cost=max_tokens) as r:
            used = await fake_llm(max_tokens)
            quota = await r.commit(used)
    except RateLimitExceeded as exc:
        raise HTTPException(429, headers=rate_limit_headers(exc.result)) from exc
    response.headers.update(rate_limit_headers(quota))
    return {"tokens_used": used, "remaining": quota.remaining}
