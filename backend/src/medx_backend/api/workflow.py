"""Staff workflow HTTP adapters for managed encounters."""

from fastapi import APIRouter, Depends, Query, Request
from medx_contracts import StaffRole
from medx_contracts.workflow import (
    EncounterActionView,
    EncounterCreate,
    EncounterView,
    EncounterWorkflow,
    WorkflowCommand,
    WorkItemView,
    WorkStatus,
)
from pydantic import AwareDatetime
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import models, store, workflow
from ..compile_trigger import fire
from ..db import get_session
from ..deps import current_user, require
from ..errors import COMMON, responses
from ..permissions import Action

router = APIRouter(tags=["workflow"])
_reader = require(Action.READ_PATIENT)


@router.post("/patients/{patient_id}/encounters", response_model=EncounterView, status_code=201,
             responses=responses(401, 403, 404, 409, 422))
async def start_visit(
    patient_id: str, body: EncounterCreate,
    user: models.User = Depends(require(Action.CREATE_PATIENT)), session: AsyncSession = Depends(get_session),
):
    receipt = await workflow.open_encounter(session, patient_id, body, user)
    await session.commit()
    return receipt


@router.get("/patients/{patient_id}/encounters", response_model=list[EncounterView], responses=COMMON)
async def patient_visits(
    patient_id: str, _: models.User = Depends(_reader), session: AsyncSession = Depends(get_session),
):
    await store.get_patient(session, patient_id)
    e = models.Encounter
    visits = await session.scalars(
        select(e).where(e.patient_id == patient_id).order_by(e.opened_at.desc(), e.encounter_id)
    )
    return [EncounterView.model_validate(visit) for visit in visits]


@router.get("/encounters/{encounter_id}/workflow", response_model=EncounterWorkflow, responses=COMMON)
async def get_workflow(
    encounter_id: str, user: models.User = Depends(_reader), session: AsyncSession = Depends(get_session),
):
    return await workflow.workflow_view(session, encounter_id, user)


@router.post("/encounters/{encounter_id}/actions", response_model=EncounterActionView, status_code=201,
             responses=responses(401, 403, 404, 409, 422))
async def act(
    encounter_id: str, body: WorkflowCommand, request: Request,
    user: models.User = Depends(current_user), session: AsyncSession = Depends(get_session),
):
    receipt = await workflow.apply_command(session, encounter_id, user, body)
    await session.commit()
    if receipt.kind == "stage_retried":
        encounter = await session.get(models.Encounter, encounter_id)
        await fire(request.app.state.compile_trigger, encounter.patient_id, receipt.action_id)
    return receipt


@router.get("/work-items", response_model=list[WorkItemView], responses=COMMON)
async def work_items(
    role: StaffRole | None = Query(default=None), encounter_id: str | None = Query(default=None),
    status: list[WorkStatus] | None = Query(default=None), updated_since: AwareDatetime | None = Query(default=None),
    limit: int | None = Query(default=None, ge=1, le=500),
    user: models.User = Depends(_reader), session: AsyncSession = Depends(get_session),
):
    items = await workflow.list_work_items(
        session, user, role=role, encounter_id=encounter_id, statuses=status, updated_since=updated_since, limit=limit,
    )
    return [WorkItemView.model_validate(item) for item in items]
