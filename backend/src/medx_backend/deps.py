"""Request dependencies: the database session, who is calling, and permission checks.

A bearer token is either a staff login token (a JWT) or a service token (starts with `mxs_`).
Staff endpoints take `current_user` or `require(action)`. Endpoints for services take
`require_service(action)` or `require_scope(scope)`. An endpoint open to both takes `current_principal`
and checks with `permissions.check`. The rules themselves are in medx_backend.permissions.
"""

from collections.abc import Callable

import jwt
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from . import models, permissions
from .db import get_session
from .errors import ApiError
from .permissions import Action, Principal, Scope
from .security import is_service_token, read_token, service_token_hash

_bearer = HTTPBearer(auto_error=False)
_UNAUTHORIZED = {"WWW-Authenticate": "Bearer"}


def _unauthorized(detail: str) -> ApiError:
    return ApiError(401, detail, "unauthorized", _UNAUTHORIZED)


async def current_principal(
    request: Request,
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
    session: AsyncSession = Depends(get_session),
) -> Principal:
    """The staff user or service behind the bearer token.

    Looked up on every request, so a deactivated user or service is locked out at once.
    """
    if creds is None:
        raise _unauthorized("not logged in")
    token = creds.credentials
    if is_service_token(token):
        service = await session.scalar(
            select(models.ServiceAccount).where(models.ServiceAccount.key_hash == service_token_hash(token))
        )
        if service is None or not service.active:
            raise _unauthorized("unknown or inactive service token")
        request.state.principal_id = service.service_id  # for the access log
        return service
    try:
        user_id = read_token(token, request.app.state.settings)
    except jwt.InvalidTokenError as e:
        raise _unauthorized(f"invalid token: {e}") from e
    user = await session.get(models.User, user_id)
    if user is None or not user.active:
        raise _unauthorized("user no longer active")
    request.state.principal_id = user.user_id  # for the access log
    return user


async def current_user(principal: Principal = Depends(current_principal)) -> models.User:
    """A logged-in staff user. A service token gets 403 here."""
    if not isinstance(principal, models.User):
        raise ApiError(403, "this endpoint is for staff; service tokens can't use it", "staff_only")
    return principal


def require(action: Action) -> Callable:
    """A staff user allowed to do `action`."""

    async def check(user: models.User = Depends(current_user)) -> models.User:
        permissions.check(user, action)
        return user

    return check


def require_service(action: Action) -> Callable:
    """A service account allowed to do `action` (its scope rule is in medx_backend.permissions)."""

    async def check(principal: Principal = Depends(current_principal)) -> models.ServiceAccount:
        if not isinstance(principal, models.ServiceAccount):
            raise ApiError(403, "this endpoint is for services; staff tokens can't use it", "service_only")
        permissions.check(principal, action)
        return principal

    return check


def require_scope(scope: Scope) -> Callable:
    """A service account holding `scope`. A staff token gets 403 here."""

    async def check(principal: Principal = Depends(current_principal)) -> models.ServiceAccount:
        if not isinstance(principal, models.ServiceAccount):
            raise ApiError(403, "this endpoint is for services; staff tokens can't use it", "service_only")
        if scope not in (principal.scopes or []):
            raise ApiError(403, f"service {principal.name!r} lacks scope {scope}", "forbidden")
        return principal

    return check
