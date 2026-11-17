"""Reading the audit log (S2-R45, audit part). Internal: admins only, left out of the contract and OpenAPI.

GET /internal/audit returns entries newest first. Filters combine with AND. Page through with
`before`: pass the `next_before` of the previous page until it is null.

Replay (S1-R68) is part of the Case Graph core and is not here.
"""

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import models
from ..db import get_session
from ..deps import require
from ..permissions import Action

router = APIRouter()

MAX_LIMIT = 500


class AuditEntryOut(BaseModel):
    id: int
    at: datetime
    actor_id: str | None = Field(description="A user_id or service_id; null for the system or the admin CLI.")
    action: str
    patient_id: str | None
    target_id: str | None
    detail: dict[str, Any]


class AuditPage(BaseModel):
    entries: list[AuditEntryOut] = Field(description="Newest first.")
    next_before: int | None = Field(description="Pass as `before` for the next page; null on the last page.")


@router.get("/internal/audit", response_model=AuditPage, include_in_schema=False)
async def read_audit(
    patient_id: str | None = Query(None),
    actor: str | None = Query(None, description="actor_id: a user_id or service_id."),
    action: str | None = Query(None, description="e.g. item_added, checkpoint_decided, login_failed."),
    since: AwareDatetime | None = Query(None, description="Inclusive."),
    until: AwareDatetime | None = Query(None, description="Exclusive."),
    before: int | None = Query(None, ge=1, description="Only entries with a smaller id (the page cursor)."),
    limit: int = Query(100, ge=1, le=MAX_LIMIT),
    _: models.User = Depends(require(Action.READ_AUDIT)),
    session: AsyncSession = Depends(get_session),
):
    a = models.AuditEntry
    q = select(a)
    for column, value in ((a.patient_id, patient_id), (a.actor_id, actor), (a.action, action)):
        if value is not None:
            q = q.where(column == value)
    if since is not None:
        q = q.where(a.at >= since)
    if until is not None:
        q = q.where(a.at < until)
    if before is not None:
        q = q.where(a.id < before)
    rows = list((await session.scalars(q.order_by(a.id.desc()).limit(limit + 1))).all())
    page = rows[:limit]
    return AuditPage(
        entries=[
            AuditEntryOut(
                id=r.id, at=r.at, actor_id=r.actor_id, action=r.action, patient_id=r.patient_id,
                target_id=r.target_id, detail=r.detail or {},
            )
            for r in page
        ],
        next_before=page[-1].id if len(rows) > limit else None,
    )
