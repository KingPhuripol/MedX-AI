"""Human Checkpoint endpoints (S1-R64). The rules live in medx_backend.checkpoints."""

from fastapi import APIRouter, Depends, Query
from medx_contracts import ConfirmedResult, TypeName
from medx_contracts.api import Checkpoint, CheckpointStatus, DecisionRequest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import checkpoints, models, store
from ..db import get_session
from ..deps import current_user, require
from ..errors import COMMON, responses
from ..permissions import Action

router = APIRouter(tags=["checkpoints"])

_reader = require(Action.READ_PATIENT)


@router.get("/checkpoints", response_model=list[Checkpoint], responses=COMMON)
async def list_checkpoints(
    patient_id: str | None = Query(default=None),
    status: CheckpointStatus = Query(default=CheckpointStatus.WAITING),
    _: models.User = Depends(_reader),
    session: AsyncSession = Depends(get_session),
):
    return [v.checkpoint for v in await checkpoints.views(session, status=status, patient_id=patient_id)]


@router.post(
    "/checkpoints/{checkpoint_id}/decision",
    response_model=ConfirmedResult,
    status_code=201,
    responses=responses(401, 403, 404, 409, 422),
    summary="Confirm, edit or reject; returns the saved ConfirmedResult",
)
async def decide(
    checkpoint_id: str,
    body: DecisionRequest,
    user: models.User = Depends(current_user),  # the role rules are in permissions.check_reviewer
    session: AsyncSession = Depends(get_session),
):
    return await checkpoints.decide(session, checkpoint_id, body, user)


@router.get(
    "/patients/{patient_id}/confirmations",
    response_model=list[ConfirmedResult],
    responses=COMMON,
    summary="Confirmation log (ConfirmedResult items) with actor and time",
)
async def confirmations(
    patient_id: str, _: models.User = Depends(_reader), session: AsyncSession = Depends(get_session)
):
    """Live decisions only. Decisions on experiment graphs (Regenerate / Ablation) are left out: they are
    not live patient data. The decision request returns them."""
    await store.get_patient(session, patient_id)
    rows = await session.scalars(
        select(models.DataItem)
        .where(models.DataItem.patient_id == patient_id, models.DataItem.data_type == TypeName.CONFIRMED_RESULT,
               store.live_items())
        .order_by(models.DataItem.available_at, models.DataItem.item_id)
    )
    return [store.load_item(r) for r in rows]
