"""Logging, request ids, the 500 Problem and the timeout and pool settings (S1-R57, S2-R47)."""

import asyncio
import json
import logging

import pytest
from fastapi.testclient import TestClient
from medx_contracts.examples import PATIENT
from sqlalchemy import text

from medx_backend import db, logs, storage
from medx_backend.config import Settings
from medx_backend.main import create_app

from .conftest import login
from .test_routes_need_auth import DOWN

STAGING = {
    "environment": "staging", "jwt_secret": "j" * 32, "s3_secret_key": "not-the-dev-secret",
    "livekit_url": "wss://lk.example.test", "livekit_api_key": "key", "livekit_api_secret": "s" * 32,
}


def access_lines(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == "medx_backend.access"]


def test_log_format_and_docs_default_by_environment():
    dev, staging = Settings(), Settings(**STAGING)
    assert (dev.log_format, dev.docs_enabled) == ("text", True)
    assert (staging.log_format, staging.docs_enabled) == ("json", False)
    assert Settings(**STAGING, log_format="text", docs_enabled=True).log_format == "text"
    with pytest.raises(ValueError):
        Settings(log_format="xml")


def test_request_id_is_kept_if_valid_and_made_otherwise():
    client = TestClient(create_app(DOWN))
    r = client.get("/health", headers={"X-Request-ID": "abc-123.x_y"})
    assert r.headers["x-request-id"] == "abc-123.x_y"
    for bad in ("has space", "x" * 65, "semi;colon"):
        made = client.get("/health", headers={"X-Request-ID": bad}).headers["x-request-id"]
        assert made != bad and len(made) == 32
    assert client.get("/health").headers["x-request-id"] != client.get("/health").headers["x-request-id"]


def test_one_access_line_per_request_with_the_route_template(client, caplog):
    nurse = login(client, "nurse-demo")
    token = nurse["Authorization"].split()[1]
    caplog.clear()
    with caplog.at_level(logging.INFO):
        r = client.get(f"/patients/{PATIENT}/timeline", params={"until": "2030-01-01T00:00:00Z"}, headers=nurse)
    [line] = access_lines(caplog)
    assert r.status_code == 200
    assert (line.method, line.path, line.status, line.principal) == (
        "GET", "/patients/{patient_id}/timeline", 200, "nurse-demo"
    )
    assert line.request_id == r.headers["x-request-id"] and line.duration_ms >= 0
    for fmt in (logs.JsonFormatter(), logs.TextFormatter()):
        out = "\n".join(fmt.format(rec) for rec in caplog.records)
        assert PATIENT not in out and "2030" not in out and token not in out and "Bearer" not in out


def test_login_access_line_has_no_password(client, caplog):
    with caplog.at_level(logging.INFO):
        client.post("/auth/login", json={"username": "nurse-demo", "password": "wrong-pass-123"})
    [line] = access_lines(caplog)
    assert (line.path, line.status, line.principal) == ("/auth/login", 401, None)
    assert "wrong-pass-123" not in "\n".join(logs.JsonFormatter().format(r) for r in caplog.records)


def test_unmatched_path_is_not_logged_raw(caplog):
    client = TestClient(create_app(DOWN))
    with caplog.at_level(logging.INFO):
        assert client.get("/patients-x/secret-id").status_code == 404
    [line] = access_lines(caplog)
    assert line.path == "unmatched"


def test_unhandled_error_is_logged_and_answered_without_details(caplog):
    app = create_app(DOWN)

    async def boom():
        raise RuntimeError("patient said: chest pain since Tuesday")

    app.add_api_route("/boom", boom)
    with caplog.at_level(logging.INFO):
        r = TestClient(app).get("/boom", headers={"X-Request-ID": "req-500"})
    assert r.status_code == 500
    assert r.json() == {"detail": "internal server error", "code": "internal_error"}
    assert r.headers["x-request-id"] == "req-500" and r.headers["x-content-type-options"] == "nosniff"
    [error] = [rec for rec in caplog.records if rec.name == "medx_backend.error"]
    assert error.exc_info is not None
    for fmt in (logs.JsonFormatter(), logs.TextFormatter()):
        out = fmt.format(error)
        assert "RuntimeError (message hidden)" in out and "chest pain" not in out
    assert [line.status for line in access_lines(caplog)] == [500]
    # The dashboard can read the 500 Problem cross-origin.
    cors = TestClient(app).get("/boom", headers={"Origin": "http://localhost:3000"})
    assert cors.status_code == 500 and cors.headers["access-control-allow-origin"] == "http://localhost:3000"


def test_json_lines_carry_the_request_id():
    record = logging.makeLogRecord({"name": "x", "levelname": "INFO", "msg": "hello %s", "args": ("there",)})
    token = logs.request_id.set("rid-1")
    try:
        logs._Context().filter(record)
    finally:
        logs.request_id.reset(token)
    line = json.loads(logs.JsonFormatter().format(record))
    assert (line["msg"], line["request_id"], line["level"]) == ("hello there", "rid-1", "INFO")


def test_safe_traceback_keeps_the_chain_without_messages():
    try:
        try:
            raise KeyError("hn-12345")
        except KeyError as e:
            raise ValueError("value 98.6") from e
    except ValueError as e:
        out = logs.safe_traceback(e)
    assert "KeyError (message hidden)" in out and "ValueError (message hidden)" in out
    assert out.index("KeyError") < out.index("ValueError")
    assert "hn-12345" not in out and "98.6" not in out and "test_ops.py" in out


def test_request_sessions_have_a_statement_timeout_and_pool_settings(settings):
    async def check(s: Settings) -> str:
        engine = db.make_engine(s)
        try:
            assert engine.pool.size() == s.db_pool_size
            async with db.make_sessionmaker(engine)() as session:
                return await session.scalar(text("SHOW statement_timeout"))
        finally:
            await engine.dispose()

    assert asyncio.run(check(settings)) == "15s"
    assert asyncio.run(check(settings.model_copy(update={"db_statement_timeout_ms": 0, "db_pool_size": 3}))) == "0"


def test_s3_client_uses_the_timeout_settings():
    s = Settings(s3_connect_timeout=1.5, s3_read_timeout=42, s3_max_attempts=4)
    config = storage.make_client(s).meta.config
    assert (config.connect_timeout, config.read_timeout) == (1.5, 42)
    assert config.retries == {"total_max_attempts": 4, "mode": "standard"}
