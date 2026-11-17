"""FastAPI app. Run with `uvicorn medx_backend.main:app`."""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from medx_contracts.api import Event

from . import __version__, db, errors, live, logs, storage, voice_tokens
from .api import audit, auth, checkpoints, events, graphs, health, patients, voice
from .compile_trigger import no_compile
from .config import Settings, get_settings
from .middleware import REQUEST_ID_HEADER, RequestContext, SecurityHeaders
from .security import LoginLimiter

log = logging.getLogger("medx_backend")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    logs.setup(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.settings = settings
        app.state.engine = db.make_engine(settings)
        app.state.sessionmaker = db.make_sessionmaker(app.state.engine)
        app.state.s3 = storage.make_client(settings)
        app.state.events = live.EventHub(settings.database_url, timeout=settings.dependency_timeout)
        app.state.events.start()
        try:
            await storage.ensure_bucket(app.state.s3, settings.s3_bucket)
        except Exception as e:  # noqa: BLE001 - start anyway, see below
            # Start anyway; /health/ready reports storage as down until it's reachable.
            log.warning("could not create bucket %r: %s", settings.s3_bucket, e)
        yield
        await app.state.events.stop()
        await app.state.engine.dispose()

    docs = settings.docs_enabled
    app = FastAPI(
        title="MedX Backend", version=__version__, lifespan=lifespan,
        docs_url="/docs" if docs else None, redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
    )
    # Replaced by the Case Graph Compiler once it exists (S1-R65); see medx_backend.compile_trigger.
    app.state.compile_trigger = no_compile
    # LiveKit join tokens for voice sessions, or fake ones in dev; see medx_backend.voice_tokens.
    app.state.token_minter = voice_tokens.make_minter(settings)
    app.state.login_limiter = LoginLimiter(settings.login_max_failures, settings.login_failure_window_seconds)
    # Added inside out: SecurityHeaders wraps CORS, which wraps RequestContext, so the 500 Problem that
    # RequestContext writes still gets the CORS and security headers.
    app.add_middleware(RequestContext)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        # Never with "*" (config.py refuses "*" outside dev). Logins use the Authorization header, not cookies.
        allow_credentials="*" not in settings.cors_origins,
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type", "Last-Event-ID", "If-None-Match", REQUEST_ID_HEADER],
        expose_headers=[REQUEST_ID_HEADER, "Retry-After", "ETag"],
    )
    app.add_middleware(SecurityHeaders, hsts=not settings.dev)
    errors.install(app)
    for module in (health, auth, patients, graphs, checkpoints, events, voice, audit):
        app.include_router(module.router)
    _add_event_schema(app)
    return app


def _add_event_schema(app: FastAPI) -> None:
    """Put the contract `Event` in the OpenAPI components. /events refers to it, but FastAPI only
    adds models that some route uses as a body or response_model. Same as the contract's stub app."""
    default = app.openapi

    def openapi() -> dict:
        if app.openapi_schema is None:
            schema = default()
            event = Event.model_json_schema(ref_template="#/components/schemas/{model}")
            components = schema.setdefault("components", {}).setdefault("schemas", {})
            components.update(event.pop("$defs", {}))
            components["Event"] = event
            app.openapi_schema = schema
        return app.openapi_schema

    app.openapi = openapi


app = create_app()
