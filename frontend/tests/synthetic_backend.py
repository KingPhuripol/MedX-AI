"""Run the real MedX API/runtime for browser tests with synthetic data and a deterministic model port."""

from contextlib import asynccontextmanager
from os import environ
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from medx_backend.config import Settings
from medx_backend.main import create_app
from medx_backend.runtime.runner import Runtime
from medx_backend.seed import seed
from medx_graph import default_registry
from tests.pharmacy_fixtures import write_references
from tests.test_runtime import FakeModel


def local_url(name: str) -> str:
    value = environ[name]
    if urlsplit(value).hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError(f"{name} must reference a disposable loopback service")
    return value


reference_directory = TemporaryDirectory(prefix="medx-staff-browser-")
settings = Settings(
    _env_file=None,
    environment="dev",
    database_url=local_url("MEDX_DATABASE_URL"),
    s3_endpoint_url=local_url("MEDX_S3_ENDPOINT_URL"),
    s3_bucket="medx-staff-browser",
    runtime_enabled=False,
    demo_password="synthetic-staff-test",
    **write_references(Path(reference_directory.name), allergy_classes=True),
)
app = create_app(settings)
base_lifespan = app.router.lifespan_context


@asynccontextmanager
async def synthetic_lifespan(instance):
    async with base_lifespan(instance):
        await seed(instance.state.sessionmaker, settings, instance.state.s3)
        references = instance.state.pharmacy
        nodes = default_registry(
            FakeModel(), catalogue=references.catalogue, fest=references.fest, ddinter=references.ddinter,
        )
        runtime = Runtime(instance.state.sessionmaker, nodes, instance.state.graph_profile, scan_s=0.25)
        instance.state.runtime = runtime
        instance.state.compile_trigger = runtime.trigger
        runtime.start()
        yield


app.router.lifespan_context = synthetic_lifespan
