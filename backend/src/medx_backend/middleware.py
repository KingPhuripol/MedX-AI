"""Pure ASGI middleware: request ids and the access log (S1-R57), and security headers (S2-R48).

Pure ASGI rather than BaseHTTPMiddleware, so the /events stream and file downloads pass through
untouched: messages are forwarded as they come, never buffered.
"""

import json
import logging
import re
import time
from uuid import uuid4

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import logs

access_log = logging.getLogger("medx_backend.access")
error_log = logging.getLogger("medx_backend.error")

REQUEST_ID_HEADER = "X-Request-ID"
_VALID_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
"""An incoming X-Request-ID is kept only if it looks like this; otherwise a new one is made."""


def _incoming_id(scope: Scope) -> str | None:
    for name, value in scope["headers"]:
        if name == b"x-request-id":
            text = value.decode("latin-1")
            return text if _VALID_ID.fullmatch(text) else None
    return None


def route_template(scope: Scope) -> str:
    """The matched route's path with its {placeholders}, e.g. /patients/{patient_id}/items.

    Never the raw path: ids in it would end up in the logs. Unmatched paths are logged as "unmatched".
    """
    route = scope.get("route")
    return getattr(route, "path", None) or "unmatched"


class RequestContext:
    """Gives every request an id (kept from X-Request-ID if valid), sends it back in the response
    header, and writes one access line when the request ends. An exception no handler caught is
    logged with the request id and answered with a 500 Problem that has no traceback in it."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        rid = _incoming_id(scope) or uuid4().hex
        scope.setdefault("state", {})["request_id"] = rid  # request.state.request_id
        token = logs.request_id.set(rid)
        started = time.perf_counter()
        status = 500
        response_started = False

        async def send_with_id(message: Message) -> None:
            nonlocal status, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status = message["status"]
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = rid
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        except Exception as e:
            error_log.error("unhandled %s", type(e).__name__, exc_info=e)
            if response_started:
                raise  # too late for a Problem; the server closes the connection
            body = json.dumps({"detail": "internal server error", "code": "internal_error"}).encode()
            await send_with_id(
                {
                    "type": "http.response.start",
                    "status": 500,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
                }
            )
            await send({"type": "http.response.body", "body": body})
        finally:
            access_log.info(
                "%s %s %s",
                scope["method"],
                route_template(scope),
                status,
                extra={
                    "request_id": rid,
                    "method": scope["method"],
                    "path": route_template(scope),
                    "status": status,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                    "principal": scope.get("state", {}).get("principal_id"),
                },
            )
            logs.request_id.reset(token)


API_CSP = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
"""For API responses (JSON, files, the event stream): nothing may load, run or frame them."""

DOCS_CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com; "
    "font-src 'self' https://fonts.gstatic.com; img-src 'self' data: https://fastapi.tiangolo.com https://cdn.redoc.ly; "
    "worker-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)
"""For /docs and /redoc, which load Swagger UI and ReDoc from a CDN. They are only served when enabled."""

DOCS_PATHS = ("/docs", "/redoc")


class SecurityHeaders:
    """Adds security headers to every response. A header the endpoint already set is kept."""

    def __init__(self, app: ASGIApp, *, hsts: bool) -> None:
        self.app = app
        self.hsts = hsts

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        docs = scope["path"].startswith(DOCS_PATHS)

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                wanted = {
                    "X-Content-Type-Options": "nosniff",
                    "Referrer-Policy": "no-referrer",
                    "X-Frame-Options": "DENY",
                    "Content-Security-Policy": DOCS_CSP if docs else API_CSP,
                    # Patient data must not sit in browser or proxy caches; files set their own policy.
                    "Cache-Control": "no-store",
                }
                if self.hsts:
                    wanted["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
                for name, value in wanted.items():
                    if name not in headers:
                        headers[name] = value
            await send(message)

        await self.app(scope, receive, send_with_headers)
