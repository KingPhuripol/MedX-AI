"""POST /auth/login, GET /me and GET /staff (S1-R61).

Repeated failed logins for one username from one client IP get 429 for a while (S2-R48); see
security.LoginLimiter and the MEDX_LOGIN_* settings.
"""

import logging

from fastapi import APIRouter, Depends, Request
from medx_contracts.api import LoginRequest, TokenResponse
from medx_contracts.api import User as UserOut
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import models, permissions, store
from ..db import get_session
from ..deps import current_user
from ..errors import ApiError
from ..security import LoginLimiter, hash_password, issue_token, verify_password

router = APIRouter(tags=["auth"])
log = logging.getLogger("medx_backend.auth")

# Compared against when the username doesn't exist, so a wrong username takes as long as a wrong password.
_DUMMY_HASH = hash_password("not-a-real-password")


def user_out(user: models.User) -> UserOut:
    return UserOut(user_id=user.user_id, display_name=user.display_name, role=user.role)


@router.post("/auth/login", response_model=TokenResponse)
async def login(body: LoginRequest, request: Request, session: AsyncSession = Depends(get_session)):
    limiter: LoginLimiter = request.app.state.login_limiter
    ip = request.client.host if request.client else "unknown"
    wait = limiter.retry_after(body.username, ip)
    if wait:
        log.warning("login refused after repeated failures")
        raise ApiError(
            429, f"too many failed logins; try again in {wait} s", "too_many_attempts", {"Retry-After": str(wait)}
        )
    # Count the try as a failure before the first await, so concurrent tries can't all get past the
    # check above. A successful login clears it below.
    limiter.failed(body.username, ip)
    user = await session.scalar(select(models.User).where(models.User.username == body.username))
    ok = verify_password(body.password, user.password_hash if user else _DUMMY_HASH)
    if user is None or not ok or not user.active:
        store.audit(session, actor_id=None, action="login_failed", username=body.username)
        await session.commit()
        raise ApiError(401, "wrong username or password", "bad_credentials")
    limiter.succeeded(body.username, ip)
    request.state.principal_id = user.user_id  # for the access log
    token, expires_at = issue_token(user.user_id, user.role, request.app.state.settings)
    store.audit(session, actor_id=user.user_id, action="login")
    await session.commit()
    return TokenResponse(access_token=token, expires_at=expires_at, user=user_out(user))


@router.get("/me", response_model=UserOut)
async def me(user: models.User = Depends(current_user)):
    return user_out(user)


@router.get("/staff", response_model=list[UserOut])
async def list_staff(user: models.User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    """Inactive accounts stay listed: earlier records still name them."""
    permissions.check(user, permissions.Action.READ_STAFF)
    return [user_out(row) for row in await session.scalars(select(models.User).order_by(models.User.user_id))]
