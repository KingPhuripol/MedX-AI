"""Security headers, the login limit, CORS, docs and what errors may echo (S2-R48)."""

import pytest
from fastapi.testclient import TestClient
from medx_contracts.examples import PATIENT

from medx_backend import storage
from medx_backend.config import DEV_S3_SECRET, Settings
from medx_backend.main import create_app
from medx_backend.middleware import API_CSP, DOCS_CSP
from medx_backend.security import LoginLimiter

from .conftest import PASSWORD, login
from .test_api import vitals
from .test_ops import STAGING
from .test_routes_need_auth import DOWN

BASE_HEADERS = {
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "x-frame-options": "DENY",
    "content-security-policy": API_CSP,
    "cache-control": "no-store",
}


def test_security_headers_on_api_responses_and_errors():
    client = TestClient(create_app(DOWN))
    for r in (client.get("/health"), client.get("/me"), client.get("/nope")):
        assert {k: r.headers.get(k) for k in BASE_HEADERS} == BASE_HEADERS
        assert "strict-transport-security" not in r.headers  # dev is plain http


def test_docs_are_on_in_dev_with_a_csp_that_lets_them_load():
    client = TestClient(create_app(DOWN))
    r = client.get("/docs")
    assert r.status_code == 200 and r.headers["content-security-policy"] == DOCS_CSP
    assert client.get("/openapi.json").status_code == 200


def test_staging_has_hsts_and_no_docs():
    client = TestClient(create_app(Settings(**STAGING, database_url=DOWN.database_url)))
    r = client.get("/health")
    assert r.headers["strict-transport-security"].startswith("max-age=")
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404
    on = TestClient(create_app(Settings(**STAGING, database_url=DOWN.database_url, docs_enabled=True)))
    assert on.get("/openapi.json").status_code == 200


def test_file_download_keeps_its_own_cache_policy(client, s3):
    nurse = login(client, "nurse-demo")
    [ref] = [i["file"] for i in client.get(f"/patients/{PATIENT}/timeline", headers=nurse).json() if "file" in i]
    r = client.get(f"/patients/{PATIENT}/files/{ref['sha256']}", headers=nurse)
    assert r.status_code == 200 and r.headers["cache-control"].startswith("private")
    assert r.headers["x-frame-options"] == "DENY"


def test_cors_wildcard_is_refused_outside_dev_and_never_sent_with_credentials():
    with pytest.raises(ValueError, match="MEDX_CORS_ORIGINS"):
        Settings(**STAGING, cors_origins=["*"])
    preflight = {"Origin": "http://localhost:3000", "Access-Control-Request-Method": "GET"}
    r = TestClient(create_app(DOWN)).options("/me", headers=preflight)
    assert r.headers["access-control-allow-origin"] == "http://localhost:3000"
    assert r.headers["access-control-allow-credentials"] == "true"
    wild = TestClient(create_app(DOWN.model_copy(update={"cors_origins": ["*"]}))).options("/me", headers=preflight)
    assert wild.headers["access-control-allow-origin"] == "*"
    assert "access-control-allow-credentials" not in wild.headers
    r = TestClient(create_app(DOWN)).get("/health", headers={"Origin": "http://localhost:3000"})
    assert "X-Request-ID" in r.headers["access-control-expose-headers"]


def test_dev_s3_secret_is_refused_outside_dev():
    with pytest.raises(RuntimeError, match="MEDX_S3_SECRET_KEY"):
        storage.make_client(Settings(**STAGING | {"s3_secret_key": DEV_S3_SECRET}))
    storage.make_client(Settings(**STAGING))


# ---------------------------------------------------------------- login limit


def bad_login(client, username: str = "nurse-demo"):
    return client.post("/auth/login", json={"username": username, "password": "wrong-password"})


def test_sixth_failed_login_gets_429_until_the_window_passes(client, db_rows):
    assert [bad_login(client).status_code for _ in range(5)] == [401] * 5
    r = bad_login(client)
    assert r.status_code == 429 and r.json()["code"] == "too_many_attempts"
    assert 0 < int(r.headers["retry-after"]) <= 300
    # Even the right password waits, and a blocked try is not checked or audited.
    right = client.post("/auth/login", json={"username": "nurse-demo", "password": PASSWORD})
    assert right.status_code == 429
    assert len(db_rows("SELECT id FROM audit_log WHERE action = 'login_failed'")) == 5
    # Another user from the same address is not affected.
    assert bad_login(client, "doctor-demo").status_code == 401
    login(client, "doctor-demo")


def test_a_successful_login_clears_the_count(client):
    for _ in range(4):
        bad_login(client)
    login(client, "nurse-demo")
    assert [bad_login(client).status_code for _ in range(5)] == [401] * 5
    assert bad_login(client).status_code == 429


def test_limiter_forgets_failures_after_the_window():
    now = [1000.0]
    limiter = LoginLimiter(max_failures=3, window=60, clock=lambda: now[0])
    for _ in range(3):
        limiter.failed("u", "1.2.3.4")
        now[0] += 10
    assert limiter.retry_after("u", "1.2.3.4") == 30  # the first failure (t=1000) expires at t=1060
    assert limiter.retry_after("u", "5.6.7.8") == 0
    now[0] = 1060.5
    assert limiter.retry_after("u", "1.2.3.4") == 0


def test_limiter_bounds_its_memory():
    now = [0.0]
    limiter = LoginLimiter(max_failures=3, window=60, clock=lambda: now[0])
    limiter.MAX_KEYS = 10
    for i in range(10):
        limiter.failed(f"u{i}", "ip")
    now[0] = 100
    limiter.failed("last", "ip")
    assert len(limiter._failures) == 10 and ("u0", "ip") not in limiter._failures
    # Recent failures can't push it over the cap either; the pair that failed least recently goes.
    limiter.failed("u5", "ip")
    for i in range(20):
        limiter.failed(f"new{i}", "ip")
    assert len(limiter._failures) == 10


def test_a_try_counts_before_the_password_is_checked(client, monkeypatch):
    """Concurrent tries can't all get past the limit: each counts before the first await."""
    from medx_backend.api import auth

    seen = []
    real = auth.verify_password

    def spy(password, hashed):
        seen.append(len(client.app.state.login_limiter._failures.get(("nurse-demo", "testclient"), ())))
        return real(password, hashed)

    monkeypatch.setattr(auth, "verify_password", spy)
    bad_login(client)
    login(client, "nurse-demo")
    assert seen == [1, 2]  # each try already counted while checking; the success then cleared them
    assert ("nurse-demo", "testclient") not in client.app.state.login_limiter._failures


# ---------------------------------------------------------------- errors don't echo secrets or patient data


def test_errors_do_not_echo_what_was_sent(client):
    secret = "PATIENT-SAYS-CHEST-PAIN"
    r = client.post("/auth/login", json={"username": "nurse-demo", "password": secret, "extra": secret})
    assert r.status_code == 422 and secret not in r.text
    r = client.post("/auth/login", json={"username": "nurse-demo", "password": 12345678})
    assert r.status_code == 422 and "12345678" not in r.text
    token = "eyJhbGciOiJIUzI1NiJ9.e30.c2lnbmF0dXJl"
    r = client.get("/me", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401 and token not in r.text
    nurse = login(client, "nurse-demo")
    for bad in ({"heart_rate": secret}, {"heart_rate": 90, "note": secret}, {"heart_rate": 90, "event_time": secret}):
        r = client.post(f"/patients/{PATIENT}/items", json=vitals("it-bad", **bad), headers=nurse)
        field = next(k for k in bad if bad[k] == secret)
        assert r.status_code == 422 and field in r.json()["detail"] and secret not in r.text, r.text
