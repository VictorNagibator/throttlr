import functools
from collections.abc import Sequence

import pytest
from flask import Flask, Request, g, request

from throttlr import (
    BackendError,
    Limiter,
    ManualClock,
    MemoryBackend,
    RateLimitResult,
    SyncLimiter,
)
from throttlr.algorithms import Algorithm
from throttlr.backends import Check, Outcome
from throttlr.integrations.flask import (
    RateLimit,
    RateLimitExtension,
    by_header,
    by_ip,
    by_network,
)


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def limiter(clock: ManualClock) -> SyncLimiter:
    return SyncLimiter(Limiter(MemoryBackend(clock=clock)))


def env(ip: str = "10.0.0.1") -> dict[str, str]:
    return {"REMOTE_ADDR": ip}


class TestDecorator:
    def test_denies_with_429_and_headers(self, limiter: SyncLimiter, clock: ManualClock) -> None:
        app = Flask(__name__)

        @app.get("/")
        @RateLimit(limiter, "1/minute")
        def root() -> str:
            return "ok"

        client = app.test_client()
        ok = client.get("/", environ_base=env())
        assert ok.status_code == 200
        assert ok.headers["RateLimit"] == '"1/m";r=0;t=60'
        denied = client.get("/", environ_base=env())
        assert denied.status_code == 429
        assert denied.json == {"detail": "Too Many Requests"}
        assert denied.headers["Retry-After"] == "60"
        clock.advance(60)
        assert client.get("/", environ_base=env()).status_code == 200

    def test_clients_and_routes_are_limited_separately(self, limiter: SyncLimiter) -> None:
        app = Flask(__name__)
        limit = RateLimit(limiter, "1/minute")

        @app.get("/users/<int:uid>")
        @limit
        def user(uid: int) -> str:
            return str(uid)

        @app.get("/other")
        @limit
        def other() -> str:
            return "other"

        client = app.test_client()
        assert client.get("/users/1", environ_base=env("1.1.1.1")).status_code == 200
        # Same rule, another URL: the route counter is shared.
        assert client.get("/users/2", environ_base=env("1.1.1.1")).status_code == 429
        assert client.get("/users/2", environ_base=env("2.2.2.2")).status_code == 200
        assert client.get("/other", environ_base=env("1.1.1.1")).status_code == 200

    def test_head_shares_the_counter_of_get(self, limiter: SyncLimiter) -> None:
        app = Flask(__name__)

        @app.get("/")
        @RateLimit(limiter, "1/minute")
        def root() -> str:
            return "ok"

        client = app.test_client()
        assert client.get("/").status_code == 200
        assert client.head("/").status_code == 429

    def test_shared_counter_without_per_route(self, limiter: SyncLimiter) -> None:
        app = Flask(__name__)
        limit = RateLimit(limiter, "1/minute", per_route=False)

        @app.get("/a")
        @limit
        def a() -> str:
            return "a"

        @app.get("/b")
        @limit
        def b() -> str:
            return "b"

        client = app.test_client()
        assert client.get("/a").status_code == 200
        assert client.get("/b").status_code == 429

    def test_the_view_sees_the_decision(self, limiter: SyncLimiter) -> None:
        app = Flask(__name__)

        @app.get("/")
        @RateLimit(limiter, "5/minute", headers="legacy")
        def root() -> dict[str, int]:
            result: RateLimitResult = g.rate_limit
            return {"remaining": result.remaining}

        response = app.test_client().get("/")
        assert response.json == {"remaining": 4}
        assert response.headers["X-RateLimit-Remaining"] == "4"

    def test_cost_function(self, limiter: SyncLimiter) -> None:
        app = Flask(__name__)

        @app.post("/")
        @RateLimit(limiter, "10/minute", cost=lambda r: len(r.get_data()))
        def root() -> str:
            return "ok"

        client = app.test_client()
        assert client.post("/", data=b"x" * 6).status_code == 200
        assert client.post("/", data=b"x" * 5).status_code == 429

    def test_async_views(self, limiter: SyncLimiter) -> None:
        pytest.importorskip("asgiref")
        app = Flask(__name__)

        @app.get("/")
        @RateLimit(limiter, "1/minute")
        async def root() -> str:
            return "ok"

        client = app.test_client()
        assert client.get("/").status_code == 200
        assert client.get("/").status_code == 429

    def test_shadow_mode_never_blocks(self, clock: ManualClock) -> None:
        limiter = SyncLimiter(Limiter(MemoryBackend(clock=clock), shadow=True))
        app = Flask(__name__)

        @app.get("/")
        @RateLimit(limiter, "1/minute")
        def root() -> str:
            return "ok"

        client = app.test_client()
        for _ in range(3):
            response = client.get("/")
            assert response.status_code == 200
            assert "RateLimit" not in response.headers

    def test_degraded_results_send_no_quota_headers(self, clock: ManualClock) -> None:
        class Down(MemoryBackend):
            async def apply(
                self, algorithm: Algorithm, checks: Sequence[Check], cost: int
            ) -> Outcome:
                raise BackendError("down")

        limiter = SyncLimiter(Limiter(Down(clock=clock), on_backend_error="deny"))
        app = Flask(__name__)

        @app.get("/")
        @RateLimit(limiter, "1/minute")
        def root() -> str:
            return "ok"

        response = app.test_client().get("/")
        assert response.status_code == 429
        assert "Retry-After" in response.headers
        assert "RateLimit" not in response.headers

    def test_configuration_errors(self, limiter: SyncLimiter) -> None:
        with pytest.raises(TypeError, match="SyncLimiter"):
            RateLimit(Limiter(), "1/minute")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="could never pass"):
            RateLimit(limiter, "1/minute", cost=2)


class TestExtension:
    def test_limits_every_request_except_exempt_ones(self, limiter: SyncLimiter) -> None:
        app = Flask(__name__)
        RateLimitExtension(
            app, limiter=limiter, rates="2/minute", exempt=lambda: request.path == "/health"
        )

        @app.get("/")
        def root() -> str:
            return "ok"

        @app.get("/health")
        def health() -> str:
            return "up"

        client = app.test_client()
        assert client.get("/").headers["RateLimit"] == '"2/m";r=1;t=30'
        assert client.get("/missing").status_code == 404  # still counted
        assert client.get("/").status_code == 429
        health_response = client.get("/health")
        assert health_response.status_code == 200
        assert "RateLimit" not in health_response.headers
        assert app.extensions["throttlr"] is not None

    def test_the_view_limit_keeps_its_headers(self, limiter: SyncLimiter) -> None:
        app = Flask(__name__)
        ext = RateLimitExtension(limiter=limiter, rates="100/minute")
        ext.init_app(app)

        @app.get("/")
        @RateLimit(limiter, "5/minute")
        def root() -> str:
            return "ok"

        response = app.test_client().get("/")
        assert response.headers["RateLimit"] == '"5/m";r=4;t=12'


class TestKeys:
    def make(self, environ: dict[str, str], headers: dict[str, str] | None = None) -> Request:
        app = Flask(__name__)
        with app.test_request_context(environ_base=environ, headers=headers or {}):
            return request._get_current_object()  # type: ignore[attr-defined,no-any-return]

    def test_by_ip(self) -> None:
        assert by_ip(self.make(env("203.0.113.7"))) == "ip:203.0.113.7"
        assert by_ip(self.make(env("2001:db8::1"))) == "ip:2001:db8::/64"

    def test_by_network(self) -> None:
        assert by_network(ipv4_prefix=24)(self.make(env("203.0.113.7"))) == "ip:203.0.113.0/24"

    def test_by_header_hashes_and_falls_back(self) -> None:
        key = by_header("X-API-Key")
        hashed = key(self.make(env(), {"X-API-Key": "secret"}))
        assert hashed.startswith("x-api-key:")
        assert "secret" not in hashed
        assert key(self.make(env("1.2.3.4"))) == "ip:1.2.3.4"


def _cost_from_query(request: Request) -> int:
    return int(request.args["cost"])


class TestInvalidRequestCost:
    @pytest.mark.parametrize("cost", [6, 999999999, 0, -3])
    @pytest.mark.parametrize("mode", ["decorator", "extension"])
    def test_400_and_nothing_consumed(self, limiter: SyncLimiter, cost: int, mode: str) -> None:
        app = Flask(__name__)

        def root() -> str:
            return "ok"

        if mode == "decorator":
            root = RateLimit(limiter, "5/minute", cost=_cost_from_query)(root)
        else:
            RateLimitExtension(app, limiter=limiter, rates="5/minute", cost=_cost_from_query)
        app.get("/")(root)
        client = app.test_client()
        bad = client.get("/", query_string={"cost": cost}, environ_overrides=env())
        assert bad.status_code == 400
        assert bad.get_json() == {"detail": "Invalid request cost"}
        assert "RateLimit" not in bad.headers
        assert "Retry-After" not in bad.headers
        ok = client.get("/", query_string={"cost": 5}, environ_overrides=env())
        assert ok.status_code == 200

    def test_shadow_mode_passes_uncounted(self, clock: ManualClock) -> None:
        shadow = SyncLimiter(Limiter(MemoryBackend(clock=clock), shadow=True))
        app = Flask(__name__)

        @app.get("/")
        @RateLimit(shadow, "5/minute", cost=_cost_from_query)
        def root() -> str:
            return repr(g.rate_limit)

        response = app.test_client().get("/", query_string={"cost": 999}, environ_overrides=env())
        assert response.status_code == 200
        assert response.get_data(as_text=True) == "None"
        assert "RateLimit" not in response.headers

    def test_non_int_cost_is_a_type_error(self, limiter: SyncLimiter) -> None:
        app = Flask(__name__)

        @app.get("/")
        @RateLimit(limiter, "5/minute", cost=lambda request: "3")  # type: ignore[arg-type,return-value]
        def root() -> str:
            return "ok"

        app.config["PROPAGATE_EXCEPTIONS"] = True
        with pytest.raises(TypeError):
            app.test_client().get("/", environ_overrides=env())


def test_async_exempt_predicate_is_rejected(limiter: SyncLimiter) -> None:
    async def exempt() -> bool:
        return False

    with pytest.raises(TypeError, match="async"):
        RateLimitExtension(limiter=limiter, rates="1/minute", exempt=exempt)  # type: ignore[arg-type]


def test_exempt_object_with_an_async_call_is_rejected(limiter: SyncLimiter) -> None:
    class Exempt:
        async def __call__(self) -> bool:
            return False

    for exempt in (Exempt(), functools.partial(Exempt())):
        with pytest.raises(TypeError, match="async"):
            RateLimitExtension(limiter=limiter, rates="1/minute", exempt=exempt)  # type: ignore[arg-type]


def test_an_awaitable_exempt_verdict_is_an_error(limiter: SyncLimiter) -> None:
    async def exempt() -> bool:
        return False

    app = Flask(__name__)
    app.config["PROPAGATE_EXCEPTIONS"] = True
    RateLimitExtension(app, limiter=limiter, rates="1/minute", exempt=lambda: exempt())  # type: ignore[arg-type, return-value]
    with pytest.raises(TypeError, match="awaitable"):
        app.test_client().get("/")
