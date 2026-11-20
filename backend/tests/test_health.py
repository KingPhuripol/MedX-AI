"""Health checks without Docker: point the app at closed ports so dependencies are down."""

from fastapi.testclient import TestClient
from medx_contracts import CONTRACT_VERSION

from medx_backend.config import Settings
from medx_backend.main import create_app

DOWN = Settings(
    database_url="postgresql+asyncpg://medx:medx@127.0.0.1:1/medx",
    s3_endpoint_url="http://127.0.0.1:1",
    dependency_timeout=0.5,
    runtime_enabled=False,  # health only; the runtime has its own tests (test_runtime_startup.py)
)


def test_live_needs_no_dependencies():
    with TestClient(create_app(DOWN)) as client:
        r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "version": "0.1.0", "contract_version": CONTRACT_VERSION}


def test_ready_reports_each_dependency_down():
    with TestClient(create_app(DOWN)) as client:
        r = client.get("/health/ready")
    assert r.status_code == 503
    body = r.json()
    assert body["status"] == "degraded"
    assert body["checks"]["database"].startswith("down")
    assert body["checks"]["storage"].startswith("down")
    assert body["runtime"] == "off"
