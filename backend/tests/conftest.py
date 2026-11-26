"""Fixtures for tests that need Postgres and S3 (the compose services).

Start them with `docker compose up -d --wait postgres s3` from the repo root. The tests use
their own database (`medx_test`, created if missing) and bucket, so the dev data is untouched.
Without the services those tests are skipped, unless MEDX_TEST_REQUIRE_SERVICES=1 (set in CI),
in which case they fail.
"""

import asyncio
import os
from contextlib import contextmanager
from pathlib import Path

import asyncpg
import boto3
import pytest
from alembic import command
from alembic.config import Config
from botocore.config import Config as BotoConfig
from fastapi.testclient import TestClient
from sqlalchemy.engine import make_url

from medx_backend import db, models, pharmacy
from medx_backend.config import Settings
from medx_backend.main import create_app
from medx_backend.seed import seed

from .pharmacy_fixtures import write_references

BACKEND = Path(__file__).resolve().parents[1]
DATABASE_URL = os.environ.get("MEDX_TEST_DATABASE_URL", "postgresql+asyncpg://medx:medx@localhost:5432/medx_test")
S3_ENDPOINT = os.environ.get("MEDX_TEST_S3_ENDPOINT_URL", "http://localhost:8333")
REQUIRE = os.environ.get("MEDX_TEST_REQUIRE_SERVICES") == "1"
PASSWORD = "test-demo-password"


def _unavailable(what: str, error: Exception):
    msg = f"{what} not reachable ({type(error).__name__}: {error}); run `docker compose up -d --wait postgres s3`"
    if REQUIRE:
        pytest.fail(msg)
    pytest.skip(msg)


def _connect_args(url: str, database: str | None = None) -> dict:
    u = make_url(url)
    return {
        "user": u.username, "password": u.password, "host": u.host, "port": u.port or 5432,
        "database": database or u.database, "timeout": 3,
    }


async def _create_database(url: str) -> None:
    conn = await asyncpg.connect(**_connect_args(url, database="postgres"))
    try:
        name = make_url(url).database
        if not await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", name):
            await conn.execute(f'CREATE DATABASE "{name}"')
    finally:
        await conn.close()


async def _truncate(url: str) -> None:
    conn = await asyncpg.connect(**_connect_args(url))
    try:
        tables = ", ".join(t.name for t in models.Base.metadata.sorted_tables)
        await conn.execute(f"TRUNCATE {tables} RESTART IDENTITY CASCADE")
    finally:
        await conn.close()


@pytest.fixture(scope="session")
def database_url() -> str:
    try:
        asyncio.run(_create_database(DATABASE_URL))
    except (OSError, asyncpg.PostgresError, TimeoutError) as e:
        _unavailable("Postgres", e)
    cfg = Config(str(BACKEND / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", DATABASE_URL)
    command.upgrade(cfg, "head")
    return DATABASE_URL


@pytest.fixture(scope="session", autouse=True)
def empty_pharmacy_directory(tmp_path_factory):
    """Keep backend test apps independent of references installed in the checkout."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pharmacy, "_DATA_DIR", tmp_path_factory.mktemp("empty-pharmacy"))
        yield


@pytest.fixture(scope="session")
def settings(database_url: str) -> Settings:
    return Settings(
        _env_file=None,
        environment="dev",
        database_url=database_url,
        s3_endpoint_url=S3_ENDPOINT,
        s3_bucket="medx-test-files",
        max_upload_mb=1,
        demo_password=PASSWORD,
        runtime_enabled=False,  # tests that need the Case Graph runtime drive one themselves (test_runtime.py)
        tmt_catalogue_path=None,
        fest_data_dir=None,
        ddinter_index_path=None,
    )


@pytest.fixture
def s3(settings: Settings):
    """Skip a test that uploads files when the S3 service is down."""
    client = boto3.client(
        "s3", endpoint_url=settings.s3_endpoint_url, aws_access_key_id=settings.s3_access_key,
        aws_secret_access_key=settings.s3_secret_key, region_name=settings.s3_region,
        config=BotoConfig(connect_timeout=2, read_timeout=5, retries={"max_attempts": 1}),
    )
    try:
        client.list_buckets()
    except Exception as e:  # noqa: BLE001 - any failure means "not reachable"
        _unavailable("S3", e)
    return client


@pytest.fixture
def client_factory(s3):
    """Start an app on a freshly truncated and seeded test database using the supplied settings."""
    @contextmanager
    def start(app_settings: Settings):
        asyncio.run(_truncate(app_settings.database_url))

        async def _seed():
            engine = db.make_engine(app_settings)
            try:
                await seed(db.make_sessionmaker(engine), app_settings, s3)
            finally:
                await engine.dispose()

        asyncio.run(_seed())
        with TestClient(create_app(app_settings)) as c:
            yield c

    return start


@pytest.fixture
def client(settings: Settings, client_factory):
    with client_factory(settings) as c:
        yield c


@pytest.fixture
def pharmacy_paths(tmp_path):
    return write_references(tmp_path)


@pytest.fixture
def pharmacy_client(settings: Settings, client_factory, pharmacy_paths):
    app_settings = settings.model_copy(update={**pharmacy_paths, "runtime_rules_only": True})
    with client_factory(app_settings) as c:
        yield c


@pytest.fixture
def raw_db(settings: Settings):
    """Run SQL directly, bypassing the app (for the append-only trigger tests)."""

    def run(sql: str, *args):
        async def go():
            conn = await asyncpg.connect(**_connect_args(settings.database_url))
            try:
                return await conn.execute(sql, *args)
            finally:
                await conn.close()

        return asyncio.run(go())

    return run


@pytest.fixture
def db_rows(settings: Settings):
    """Fetch rows directly, bypassing the app."""

    def run(sql: str, *args) -> list[dict]:
        async def go():
            conn = await asyncpg.connect(**_connect_args(settings.database_url))
            try:
                return [dict(r) for r in await conn.fetch(sql, *args)]
            finally:
                await conn.close()

        return asyncio.run(go())

    return run


def login(client: TestClient, user: str) -> dict[str, str]:
    r = client.post("/auth/login", json={"username": user, "password": PASSWORD})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}
