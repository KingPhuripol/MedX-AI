"""Every route needs a token, except the public ones listed here. Runs without Docker."""

import re

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from medx_contracts.api import build_app

from medx_backend.config import Settings
from medx_backend.main import create_app

PUBLIC = {"/health", "/health/ready", "/auth/login", "/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"}

# Dependencies are down, so a route that skipped auth would fail some other way, not with 401.
DOWN = Settings(
    database_url="postgresql+asyncpg://medx:medx@127.0.0.1:1/medx",
    s3_endpoint_url="http://127.0.0.1:1",
    dependency_timeout=0.5,
    runtime_enabled=False,  # auth only; don't build the Gateway from the developer's .env
)


def walk(routes, prefix: str = ""):
    """(path, route) for every route. FastAPI 0.16x keeps each included router as one entry in app.routes."""
    for route in routes:
        included = getattr(route, "original_router", None)
        if included is not None:
            yield from walk(included.routes, prefix + route.include_context.prefix)
        else:
            yield prefix + route.path, route


def protected_routes() -> tuple[list[tuple[str, str]], set[tuple[str, str]]]:
    """Every protected route, and the internal ones among them (left out of the OpenAPI document)."""
    found, internal = [], set()
    for path, route in walk(create_app(DOWN).routes):
        if path in PUBLIC:
            continue
        assert isinstance(route, APIRoute), f"{path} is not an API route; add it to PUBLIC or protect it"
        ops = [(method, path) for method in sorted(route.methods)]
        found += ops
        if not route.include_in_schema:
            internal.update(ops)
    return found, internal


ROUTES, INTERNAL = protected_routes()


def test_the_walk_finds_every_contract_operation():
    contract = {
        (method.upper(), path) for path, ops in build_app().openapi()["paths"].items() for method in ops
    }
    assert set(ROUTES) - INTERNAL == contract - {("POST", "/auth/login")}
    assert all(path.startswith("/internal/") for _, path in INTERNAL)


@pytest.fixture(scope="module")
def client():
    with TestClient(create_app(DOWN)) as c:
        yield c


@pytest.mark.parametrize(("method", "path"), ROUTES, ids=[f"{m} {p}" for m, p in ROUTES])
@pytest.mark.parametrize("auth", [None, "Bearer not-a-token"])
def test_route_needs_a_valid_token(client, method, path, auth):
    url = re.sub(r"\{[^}]+\}", "x", path)
    headers = {"Authorization": auth} if auth else {}
    r = client.request(method, url, headers=headers)
    assert r.status_code == 401, r.text
    body = r.json()
    assert set(body) == {"detail", "code"} and body["code"] == "unauthorized"
    assert r.headers["www-authenticate"] == "Bearer"
