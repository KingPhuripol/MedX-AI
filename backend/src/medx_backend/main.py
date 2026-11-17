"""FastAPI app. Run with `uvicorn medx_backend.main:app`."""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from . import __version__, db, storage
from .api import health
from .config import Settings, get_settings

log = logging.getLogger("medx_backend")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.settings = settings
        app.state.engine = db.make_engine(settings)
        app.state.sessionmaker = db.make_sessionmaker(app.state.engine)
        app.state.s3 = storage.make_client(settings)
        try:
            await storage.ensure_bucket(app.state.s3, settings.s3_bucket)
        except Exception as e:  # noqa: BLE001 - start anyway, see below
            # Start anyway; /health/ready reports storage as down until it's reachable.
            log.warning("could not create bucket %r: %s", settings.s3_bucket, e)
        yield
        await app.state.engine.dispose()

    app = FastAPI(title="MedX Backend", version=__version__, lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(health.router)
    return app


app = create_app()
