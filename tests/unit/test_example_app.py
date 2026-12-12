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

        health = await client.get("/health")
        assert health.status_code == 200
        assert "RateLimit" not in health.headers
