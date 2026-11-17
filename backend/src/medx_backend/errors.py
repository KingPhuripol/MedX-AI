"""Every error response has the contract's `Problem` shape: {"detail": str, "code": str | null}."""

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from medx_contracts.api import Problem
from pydantic import ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException


def responses(*codes: int) -> dict[int | str, dict[str, Any]]:
    """OpenAPI `responses=` entry: these status codes return a Problem."""
    return {code: {"model": Problem} for code in codes}


COMMON = responses(401, 403, 404)


class ApiError(Exception):
    def __init__(self, status: int, detail: str, code: str | None = None, headers: dict[str, str] | None = None):
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.code = code
        self.headers = headers


def not_found(what: str, ident: str) -> ApiError:
    return ApiError(404, f"{what} {ident!r} not found", "not_found")


def _problem(status: int, detail: str, code: str | None, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse({"detail": detail, "code": code}, status_code=status, headers=headers)


def _messages(errors: list[dict]) -> str:
    parts = []
    for e in errors:
        loc = ".".join(str(p) for p in e.get("loc", ()) if p != "body")
        parts.append(f"{loc}: {e.get('msg')}" if loc else str(e.get("msg")))
    return "; ".join(parts)


def install(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError):
        return _problem(exc.status, exc.detail, exc.code, exc.headers)

    @app.exception_handler(RequestValidationError)
    async def _request_invalid(_: Request, exc: RequestValidationError):
        return _problem(422, _messages(exc.errors()), "validation_error")

    @app.exception_handler(ValidationError)
    async def _model_invalid(_: Request, exc: ValidationError):
        # Raised when the server re-validates a record after setting its own fields (e.g. available_at).
        return _problem(422, _messages(exc.errors()), "validation_error")

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_: Request, exc: StarletteHTTPException):
        return _problem(exc.status_code, str(exc.detail), None, getattr(exc, "headers", None))
