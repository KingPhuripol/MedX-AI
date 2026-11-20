"""Liveness and readiness checks, for docker compose and the frontend."""

import asyncio
import logging

from fastapi import APIRouter, Request, Response, status
from medx_contracts import CONTRACT_VERSION

from .. import __version__, db, storage

router = APIRouter(prefix="/health", tags=["health"])
log = logging.getLogger(__name__)


@router.get("")
async def live() -> dict:
    """The process is up. Doesn't touch Postgres or storage."""
    return {"status": "ok", "version": __version__, "contract_version": CONTRACT_VERSION}


@router.get("/ready")
async def ready(request: Request, response: Response) -> dict:
    """Postgres and object storage both answer. 503 if either doesn't."""
    state = request.app.state
    timeout = state.settings.dependency_timeout
    checks = {
        "database": db.ping(state.engine),
        # Creates the bucket if it's missing, so storage that was wiped or replaced recovers on its own.
        "storage": storage.ensure_bucket(state.s3, state.settings.s3_bucket),
    }
    results: dict[str, str] = {}
    for name, check in checks.items():
        try:
            await asyncio.wait_for(check, timeout=timeout + 1)
            results[name] = "ok"
        except Exception as e:  # noqa: BLE001 - any failure means "down"; the log has the detail
            log.warning("readiness check %s failed: %s", name, e)
            results[name] = f"down: {type(e).__name__}"

    ok = all(v == "ok" for v in results.values())
    if not ok:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    # Informational: "models", "rules_only" (MEDX_RUNTIME_RULES_ONLY), "missing_models" (dev with
    # required slots unserved) or "off" (MEDX_RUNTIME_ENABLED=false).
    runtime = getattr(state, "runtime", None)
    return {"status": "ok" if ok else "degraded", "checks": results,
            "runtime": runtime.mode if runtime is not None else "off"}
