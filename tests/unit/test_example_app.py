"""The example app in examples/ must keep working: it is the first thing readers try."""

import httpx
from examples.fastapi_app import app


async def test_example_app_routes() -> None:
    transport = httpx.ASGITransport(app=app, client=("9.9.9.9", 1))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        search = await client.get("/search", params={"q": "cats"})
        assert search.status_code == 200
        assert search.headers["RateLimit"].startswith('"30/m";r=29')

        generate = await client.post("/v1/generate", headers={"X-API-Key": "demo"})
        assert generate.json()["remaining"] == 9
        assert generate.headers["RateLimit-Policy"].count("q=") == 2

        complete = await client.get("/v1/complete", params={"max_tokens": 4000})
        assert complete.headers["RateLimit"].startswith('"100000/m";r=96000')

        chat = await client.get("/v1/chat", params={"max_tokens": 4000})
        # 4000 reserved, 1000 used: 3000 refunded.
        assert chat.json() == {"tokens_used": 1000, "remaining": 99000}
        assert chat.headers["RateLimit"].startswith('"100000/m";r=99000')

        too_big = await client.get("/v1/chat", params={"max_tokens": 100000})
        assert too_big.status_code == 429
        assert "Retry-After" in too_big.headers

        # Client-controlled values never cause a 500.
        for path in ("/v1/chat", "/v1/complete"):
            for bad in ("0", "-5", "999999999", "abc"):
                response = await client.get(path, params={"max_tokens": bad})
                assert response.status_code in (400, 422), (path, bad)

        health = await client.get("/health")
        assert health.status_code == 200
        assert "RateLimit" not in health.headers
