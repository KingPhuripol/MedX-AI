"""Managed encounter commands and reads. The route owns the commit."""

from collections.abc import Sequence
from datetime import datetime
from typing import Literal
from uuid import uuid4

from medx_contracts import StaffRole, TypeName
from medx_contracts.common import stable_hash
from medx_contracts.workflow import (
    DISPENSE_CHECKLIST,
    CallPatient,
    CompleteNoMedication,
    EncounterActionView,
    EncounterCreate,
    EncounterView,
    EncounterWorkflow,
    HandOver,
    HoldPrescription,
    Recipient,
    RecordPharmacyReview,
    ReferToDepartment,
    RetryStage,
    WorkflowCommand,
    WorkflowCommandOption,
    WorkflowReviewView,
    WorkItemView,
    WorkKind,
    WorkStatus,
)
from medx_graph.compiler import Stage
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from . import checkpoints, events, models, permissions, store
from . import workflow_state as state
from .errors import ApiError, not_found
from .permissions import Action
from .runtime import jobs
from .workflow_state import reconcile_encounter


async def encounter_for_patient(session: AsyncSession, patient_id: str, encounter_id: str | None):
    if encounter_id is None:
        return None
    encounter = await session.get(models.Encounter, encounter_id, populate_existing=True)
    return encounter if encounter is not None and encounter.patient_id == patient_id else None


async def locked_encounter(session: AsyncSession, encounter_id: str) -> models.Encounter:
    encounter = await session.get(models.Encounter, encounter_id)
    if encounter is None:
        raise not_found("encounter", encounter_id)
    await store.lock_patient(session, encounter.patient_id)
    return await session.get(models.Encounter, encounter_id, populate_existing=True)


async def _active_voice(
    session: AsyncSession, patient_id: str, encounter_id: str | None = None, *, lock: bool = True,
) -> bool:
    """For writes, check deadlines after locking rows, including a concurrent move to extracting."""
    v = models.VoiceSessionRow
    query = select(v).where(v.patient_id == patient_id, v.status.in_(("active", "extracting")))
    if encounter_id is not None:
        query = query.where(v.encounter_id == encounter_id)
    if lock:
        query = query.order_by(v.session_id).with_for_update().execution_options(populate_existing=True)
    rows = list(await session.scalars(query))
    now = store.now()
    return any(
        (row.status == "active" and row.expires_at > now)
        or (row.status == "extracting" and row.extracting_deadline is not None and row.extracting_deadline > now)
        for row in rows
    )


def _replay(action: models.EncounterAction, digest: str) -> dict:
    if action.request_hash != digest:
        raise ApiError(409, "This command ID was already used for a different request.", "idempotency_conflict")
    return action.receipt


async def open_encounter(
    session: AsyncSession, patient_id: str, body: EncounterCreate, user: models.User,
) -> EncounterView:
    permissions.check(user, Action.CREATE_PATIENT)
    await store.lock_patient(session, patient_id)
    patient = await session.get(models.Patient, patient_id, populate_existing=True)
    if patient is None:
        raise not_found("patient", patient_id)
    a, e = models.EncounterAction, models.Encounter
    digest = stable_hash(body)
    previous = await session.scalar(
        select(a).join(e, e.encounter_id == a.encounter_id).where(
            e.patient_id == patient_id, a.kind == "encounter_opened",
            a.actor_id == user.user_id, a.command_id == body.command_id,
        )
    )
    if previous is not None:
        return EncounterView.model_validate(_replay(previous, digest))
    if patient.encounter_id != body.expected_current_encounter_id:
        raise ApiError(409, "Reload the patient's current encounter before starting another.", "stale_encounter")
    current = await session.scalar(select(e).where(e.patient_id == patient_id, e.retired_at.is_(None)))
    if current is not None and not any(
        a.kind == "nurse_handoff" for a in await state.actions(session, current)
    ):
        raise ApiError(409, "Finish the current intake before starting another.", "active_encounter")
    if await _active_voice(session, patient_id):
        raise ApiError(
            409, "Finish the active or extracting voice session before starting a visit.", "active_voice_session"
        )
    if current is not None:
        current.retired_at = store.now()
        await record_action(session, current, user.user_id, "intake_retired")
        if not await reconcile_encounter(session, current.encounter_id, emit=False):
            current.revision += 1
        # Release the partial unique index slot before adding the next intake.
        await session.flush()

    encounter = e(
        encounter_id=f"e-{uuid4().hex}", patient_id=patient_id, opened_by=user.user_id,
        opened_at=store.now(), revision=1,
    )
    session.add(encounter)
    patient.encounter_id = encounter.encounter_id
    await session.flush()
    await reconcile_encounter(session, encounter.encounter_id, emit=False)
    receipt = EncounterView.model_validate(encounter)
    await record_action(
        session, encounter, user.user_id, "encounter_opened", command_id=body.command_id,
        request_hash=digest, receipt=receipt.model_dump(mode="json"),
    )
    await events.workflow_updated(session, patient_id=patient_id)
    return receipt


async def record_action(
    session: AsyncSession, encounter: models.Encounter, actor_id: str, kind: str, *,
    reviewed_order_ids: list[str] | None = None, snapshot_hash: str | None = None,
    department: str | None = None, handoff_source: Literal["manual", "checkpoint"] | None = None,
    handoff_basis_graph_id: str | None = None, received_by: Recipient | None = None,
    receiver_name: str | None = None, checklist: list[str] | None = None, **references,
) -> EncounterActionView:
    action = models.EncounterAction(
        action_id=f"a-{uuid4().hex}", encounter_id=encounter.encounter_id, kind=kind, actor_id=actor_id,
        created_at=store.now(), **references,
    )
    view = EncounterActionView.model_validate(action).model_copy(update={
        "reviewed_order_ids": reviewed_order_ids or [], "snapshot_hash": snapshot_hash,
        "department": department, "handoff_source": handoff_source, "handoff_basis_graph_id": handoff_basis_graph_id,
        "received_by": received_by, "receiver_name": receiver_name, "checklist": checklist or [],
    })
    if "receipt" not in references:
        action.receipt = view.model_dump(mode="json")
    session.add(action)
    store.audit(
        session, actor_id=actor_id, action=kind, patient_id=encounter.patient_id, target_id=action.action_id,
        encounter_id=encounter.encounter_id,
    )
    return view


async def workflow_view(session: AsyncSession, encounter_id: str, user: models.User) -> EncounterWorkflow:
    encounter = await session.get(models.Encounter, encounter_id)
    if encounter is None:
        raise not_found("encounter", encounter_id)
    history = await state.actions(session, encounter)
    w = models.WorkItem
    work = list(await session.scalars(
        select(w).where(w.encounter_id == encounter_id).order_by(w.created_at, w.work_item_id)
    ))
    output, run, graph = models.Output, models.NodeRunRow, models.Graph
    alert_rows = await session.execute(
        select(output, run.graph_id).select_from(graph)
        .join(run, run.graph_id == graph.graph_id)
        .join(output, run.output_ids.contains(func.jsonb_build_array(output.output_id)))
        .where(graph.patient_id == encounter.patient_id, graph.encounter_id == encounter_id, ~graph.experiment,
               output.output_type == TypeName.ALERTS, output.origin == "node")
        .order_by(output.produced_at, output.output_id, run.graph_id)
    )
    alerts = {}
    alert_graph_ids: dict[str, set[str]] = {}
    for row, graph_id in alert_rows:
        alerts[row.output_id] = row
        alert_graph_ids.setdefault(row.output_id, set()).add(graph_id)
    latest = await state.attempts(session, encounter_id)
    handoff = state.current_handoff(history, latest.get(Stage.T1))
    orders = await state.active_orders(session, encounter)
    holds = state.outstanding_holds(history)
    reviews = []
    for stage, attempt in latest.items():
        usable = await state.previous_review(session, attempt)
        reason = None if attempt.has_decision else attempt.blocked_reason
        reviews.append(WorkflowReviewView(
            stage=stage, job_id=attempt.job.id, graph_id=attempt.job.graph_id,
            checkpoint_node_id=attempt.run.node_id if attempt.run else None,
            failure_code=reason if reason in state.RETRY_REASONS else None,
            stale_reason=reason if usable is not None and usable is not attempt else None,
            last_usable_graph_id=usable.job.graph_id if usable else None,
            last_usable_checkpoint_node_id=usable.run.node_id if usable else None,
        ))

    return EncounterWorkflow(
        encounter=EncounterView.model_validate(encounter), work_items=[WorkItemView.model_validate(item) for item in work],
        actions=[
            EncounterActionView.model_validate(action.receipt if "action_id" in action.receipt else action)
            for action in history
        ],
        alerts=[store.load_output(row) for row in alerts.values()],
        alert_graph_ids={output_id: sorted(ids) for output_id, ids in alert_graph_ids.items()},
        active_order_ids=sorted(orders), reviews=reviews,
        current_handoff_action_id=handoff.action_id if handoff else None,
        available_commands=_available_commands(
            user, work, latest, orders, holds, history,
            can_retire=not await _active_voice(session, encounter.patient_id, encounter_id, lock=False),
            can_refer=handoff is None and not _closed(history),
        ),
    )


async def list_work_items(
    session: AsyncSession, user: models.User, *, role: StaffRole | None = None, encounter_id: str | None = None,
    statuses: Sequence[WorkStatus] | None = None, updated_since: datetime | None = None, limit: int | None = None,
) -> list[models.WorkItem]:
    w = models.WorkItem
    query = select(w).where(w.status.in_(statuses or state.ACTIVE))
    if user.role != StaffRole.ADMIN:
        if role is not None and role != user.role:
            raise ApiError(403, "Only admins may select another role's worklist.", "forbidden")
        query = query.where(w.owner_role == user.role, or_(w.assignee_id.is_(None), w.assignee_id == user.user_id))
    elif role is not None:
        query = query.where(w.owner_role == role)
    if encounter_id is not None:
        query = query.where(w.encounter_id == encounter_id)
    if updated_since is not None:
        query = query.where(w.updated_at >= updated_since)
    if limit is not None:
        # A capped list keeps the newest changes, which is what a history view needs.
        return list(await session.scalars(query.order_by(w.updated_at.desc(), w.work_item_id.desc()).limit(limit)))
    return list(await session.scalars(query.order_by(w.created_at, w.work_item_id)))


async def _latest_review(
    session: AsyncSession, encounter: models.Encounter, kind: WorkKind, graph_id: str, node_id: str, *,
    allow_held: bool = False,
) -> models.WorkItem:
    await reconcile_encounter(session, encounter.encounter_id, emit=False)
    w = models.WorkItem
    item = await session.scalar(select(w).where(w.encounter_id == encounter.encounter_id, w.kind == kind,
                                                w.status.in_(state.ACTIVE)))
    if item is None or (item.graph_id, item.checkpoint_node_id) != (graph_id, node_id):
        raise ApiError(409, "Open the latest review for this encounter.", "stale_checkpoint")
    if item.status != WorkStatus.OPEN and not (allow_held and item.blocked_reason == "active_hold"):
        raise ApiError(409, f"This review is blocked: {item.blocked_reason}.", "review_blocked")
    return item


async def verify_stage_review(
    session: AsyncSession, encounter: models.Encounter, graph_id: str, node_id: str, role: StaffRole,
) -> models.WorkItem:
    kind = WorkKind.T1_REVIEW if role == StaffRole.NURSE else WorkKind.T2_REVIEW
    return await _latest_review(session, encounter, kind, graph_id, node_id)


async def check_order(
    session: AsyncSession, encounter: models.Encounter, actor: models.User, item,
) -> models.EncounterAction | None:
    """Check an order against the current visit and any hold on its predecessor."""
    if not item.entries:
        raise ApiError(422, "A new prescription needs at least one medication.", "empty_order_list")
    history = await state.actions(session, encounter)
    hold = state.outstanding_holds(history).get(item.supersedes_item_id)
    if hold is not None:
        order = await session.get(models.DataItem, hold.order_item_id)
        if order is None or actor.user_id != order.payload.get("ordered_by"):
            raise ApiError(403, "Only the ordering doctor may revise this held prescription.", "not_prescribing_doctor")
        return hold
    if _closed(history):
        raise ApiError(409, "This encounter already has a completed disposition.", "encounter_closed")
    if item.supersedes_item_id is not None:
        raise ApiError(409, "This prescription has no open hold to resolve.", "invalid_transition")
    latest = await state.attempts(session, encounter.encounter_id)
    if state.current_handoff(history, latest.get(Stage.T1)) is None:
        raise ApiError(409, "The nurse's current handoff is still required.", "pending_review_exists")
    if Stage.T2 in latest and not latest[Stage.T2].has_decision:
        raise ApiError(409, "Complete the current clinical review before prescribing.", "pending_review_exists")
    return None


_COMMANDS = {
    "complete_no_medication": Action.COMPLETE_ENCOUNTER,
    "refer_to_department": Action.REFER_TO_DEPARTMENT,
    "hold_prescription": Action.HOLD_PRESCRIPTION,
    "record_pharmacy_review": Action.RECORD_PHARMACY_REVIEW,
    "retry_stage": Action.RETRY_WORK_ITEM,
    "call_patient": Action.CALL_PATIENT,
    "hand_over": Action.HAND_OVER_MEDICATION,
}


def _closed(history: list[models.EncounterAction]) -> bool:
    return any(action.kind in ("completed_no_medication", "pharmacy_review_recorded") for action in history)


def _owns_work(user: models.User, work: models.WorkItem) -> bool:
    return user.role == StaffRole.ADMIN or (
        work.owner_role == user.role and work.assignee_id in (None, user.user_id)
    )


def _available_commands(
    user: models.User, work: list[models.WorkItem], latest: dict[Stage, state.Attempt],
    orders: dict[str, models.DataItem], holds: dict[str, models.EncounterAction], history: list[models.EncounterAction],
    *, can_retire: bool, can_refer: bool,
) -> list[WorkflowCommandOption]:
    options = []
    for item in work:
        if item.status not in state.ACTIVE or not _owns_work(user, item):
            continue
        suggested = {}
        stage = state.REVIEW_STAGES.get(item.kind)
        attempt = latest.get(stage)
        if stage is not None and (attempt is None or attempt.job.id != item.compile_job_id or attempt.has_decision):
            continue
        if can_refer and item.kind in (WorkKind.INTAKE, WorkKind.T1_REVIEW):
            suggested["refer_to_department"] = []
        if attempt is not None and attempt.blocked_reason in state.RETRY_REASONS:
            if attempt.blocked_reason == item.blocked_reason:
                suggested["retry_stage"] = []
        elif item.kind == WorkKind.DOCTOR_CONSULT and item.status == WorkStatus.OPEN and not orders and can_retire:
            suggested["complete_no_medication"] = []
        elif item.kind == WorkKind.PHARMACY_REVIEW and attempt is not None and attempt.blocked_reason is None:
            eligible = sorted(set(orders) - holds.keys())
            if eligible and (item.status == WorkStatus.OPEN or item.blocked_reason == "active_hold"):
                suggested["hold_prescription"] = eligible
            if item.status == WorkStatus.OPEN and orders and not holds and can_retire:
                suggested["record_pharmacy_review"] = sorted(orders)
        elif item.kind == WorkKind.DISPENSE and item.status == WorkStatus.OPEN:
            signed = state.signed_review(history)
            reviewed = sorted(signed.receipt.get("reviewed_order_ids", [])) if signed else []
            suggested["call_patient"] = reviewed
            if signed and state.called_for(history, signed):
                suggested["hand_over"] = reviewed
        options.extend(
            WorkflowCommandOption(kind=kind, work_item_id=item.work_item_id, expected_revision=item.revision,
                                  order_item_ids=targets)
            for kind, targets in suggested.items() if permissions.allowed(user, _COMMANDS[kind])
        )
    return options


async def _checked_work(
    session: AsyncSession, encounter: models.Encounter, user: models.User, command: WorkflowCommand,
) -> models.WorkItem:
    await reconcile_encounter(session, encounter.encounter_id, emit=False)
    work = await session.get(models.WorkItem, command.work_item_id)
    if work is None or work.encounter_id != encounter.encounter_id:
        raise not_found("work item", command.work_item_id)
    if not _owns_work(user, work):
        raise ApiError(403, "This work belongs to another staff member or role.", "forbidden")
    if (work.revision == command.expected_revision and work.status == WorkStatus.COMPLETED
            and work.kind == WorkKind.DISPENSE and isinstance(command, (CallPatient, HandOver))):
        raise ApiError(409, "This prescription was already handed over.", "already_dispensed")
    if work.revision != command.expected_revision or work.status not in state.ACTIVE:
        raise ApiError(409, "Reload the current work before acting.", "stale_work_item")
    return work


async def _retire(session: AsyncSession, encounter: models.Encounter) -> None:
    if await _active_voice(session, encounter.patient_id, encounter.encounter_id):
        raise ApiError(409, "Finish the voice session before completing this visit.", "active_voice_session")
    if encounter.retired_at is None:
        encounter.retired_at = store.now()


async def _pharmacy_basis(
    session: AsyncSession, encounter: models.Encounter, work: models.WorkItem, *, allow_held: bool = False,
) -> tuple[models.Graph, list[str]]:
    if work.kind != WorkKind.PHARMACY_REVIEW or work.graph_id is None or not work.checkpoint_node_id:
        raise ApiError(409, "Open the current pharmacy review first.", "invalid_transition")
    allowed = work.status == WorkStatus.OPEN or (allow_held and work.blocked_reason == "active_hold")
    if not allowed:
        raise ApiError(409, "The pharmacy review is still blocked.", "review_blocked")
    if await checkpoints.pharmacy_review_is_stale(session, work.graph_id):
        raise ApiError(409, "Open the newer pharmacy report.", "stale_pharmacy_review")
    graph = await session.get(models.Graph, work.graph_id, populate_existing=True)
    loaded = store.load_graph(graph)
    pharma = loaded.node("pharma")
    active = await state.active_orders(session, encounter)
    # Check against the report's actual Pharma inputs, not its trigger or current patient pointer.
    snapshot_items = graph.snapshot["items"]
    orders = sorted(
        item["item_id"] for item in snapshot_items
        if item["item_id"] in pharma.input_item_ids
        and item["data_type"] == TypeName.MEDICATION_LIST
        and item.get("list_kind") == "new_order"
    )
    if not orders or set(orders) != set(active):
        raise ApiError(409, "The active prescription batches have changed.", "stale_pharmacy_review")
    return graph, orders


async def _dispense_basis(
    session: AsyncSession, encounter: models.Encounter, work: models.WorkItem,
) -> tuple[models.EncounterAction, list[models.EncounterAction]]:
    """The signed pharmacy review a dispense is tied to, and the history it was checked against."""
    history = await state.actions(session, encounter)
    signed = state.signed_review(history)
    if work.kind != WorkKind.DISPENSE or signed is None:
        raise ApiError(409, "Sign the pharmacy review before dispensing.", "invalid_transition")
    if any(a.kind == "dispensed" for a in history):
        raise ApiError(409, "This prescription was already handed over.", "already_dispensed")
    if set(await state.active_orders(session, encounter)) != set(signed.receipt.get("reviewed_order_ids", [])):
        raise ApiError(409, "A newer prescription revision exists. It needs a new pharmacy review.", "stale_prescription")
    t3 = (await state.attempts(session, encounter.encounter_id)).get(Stage.T3)
    if t3 is not None and not t3.has_decision:
        raise ApiError(409, "New evidence needs a newer pharmacy review first.", "newer_review_pending")
    if work.status != WorkStatus.OPEN:
        raise ApiError(409, f"This dispense is blocked: {work.blocked_reason}.", "review_blocked")
    return signed, history


async def apply_command(
    session: AsyncSession, encounter_id: str, user: models.User, command: WorkflowCommand,
) -> EncounterActionView:
    permissions.check(user, _COMMANDS[command.kind])
    encounter = await locked_encounter(session, encounter_id)
    a = models.EncounterAction
    digest = stable_hash(command)
    saved = await session.scalar(select(a).where(
        a.encounter_id == encounter_id, a.actor_id == user.user_id, a.command_id == command.command_id,
        a.kind != "encounter_opened",
    ))
    if saved is not None:
        return EncounterActionView.model_validate(_replay(saved, digest))

    work = await _checked_work(session, encounter, user, command)
    confirmation = None
    references = {
        "work_item_id": work.work_item_id, "graph_id": work.graph_id,
        "checkpoint_node_id": work.checkpoint_node_id, "command_id": command.command_id, "request_hash": digest,
    }
    if isinstance(command, CompleteNoMedication):
        if work.kind != WorkKind.DOCTOR_CONSULT or work.status != WorkStatus.OPEN:
            raise ApiError(409, "Finish the required reviews before completing the consultation.", "review_blocked")
        if await state.active_orders(session, encounter):
            raise ApiError(409, "This visit has an active prescription.", "active_orders_exist")
        await _retire(session, encounter)
        action_kind = "completed_no_medication"
        references["reason"] = command.note
    elif isinstance(command, ReferToDepartment):
        history = await state.actions(session, encounter)
        t1 = (await state.attempts(session, encounter_id)).get(Stage.T1)
        if (work.kind not in (WorkKind.INTAKE, WorkKind.T1_REVIEW) or _closed(history)
                or state.current_handoff(history, t1) is not None):
            raise ApiError(409, "Open the current nurse intake before choosing a department.", "invalid_transition")
        action_kind = "nurse_handoff"
        references.update(
            graph_id=t1.graph.graph_id if t1 and t1.graph else None,
            checkpoint_node_id=None,
            department=command.department.value,
            handoff_source="manual",
            handoff_basis_graph_id=t1.job.graph_id if t1 else None,
            reason=(command.rationale or "").strip() or None,
        )
    elif isinstance(command, HoldPrescription):
        _, reviewed = await _pharmacy_basis(session, encounter, work, allow_held=True)
        if command.order_item_id not in reviewed:
            raise ApiError(422, "Select an active prescription batch in this review.", "invalid_order_target")
        if command.order_item_id in state.outstanding_holds(await state.actions(session, encounter)):
            raise ApiError(409, "This prescription batch is already on hold.", "active_hold")
        action_kind = command.kind
        references.update(order_item_id=command.order_item_id, reason=command.reason)
    elif isinstance(command, RecordPharmacyReview):
        graph, reviewed = await _pharmacy_basis(session, encounter, work)
        await _retire(session, encounter)
        confirmation = await checkpoints.save_decision(
            session, checkpoints.checkpoint_id(work.graph_id, work.checkpoint_node_id), command.decision, user,
            managed_pharmacy=True,
        )
        action_kind = "pharmacy_review_recorded"
        references.update(
            confirmation_item_id=confirmation.item_id, reviewed_order_ids=reviewed, snapshot_hash=graph.snapshot_hash,
        )
    elif isinstance(command, (CallPatient, HandOver)):
        signed, history = await _dispense_basis(session, encounter, work)
        reviewed = signed.receipt["reviewed_order_ids"]
        # Tie the record to what was signed: the same order batches and Snapshot.
        references.update(related_action_id=signed.action_id, reason=(command.note or "").strip() or None)
        tie = {"reviewed_order_ids": reviewed, "snapshot_hash": signed.receipt.get("snapshot_hash")}
        if isinstance(command, CallPatient):
            action_kind = "patient_called"
            references.update(tie)
        else:
            if sorted(command.checklist) != sorted(DISPENSE_CHECKLIST):  # sorted, so a duplicate fails too
                raise ApiError(422, "Tick every double-check item once before handover.", "checklist_incomplete")
            name = (command.receiver_name or "").strip()
            if command.received_by == Recipient.RELATIVE and not name:
                raise ApiError(422, "Enter the relative's name.", "receiver_name_required")
            if not state.called_for(history, signed):
                raise ApiError(409, "Call the patient before handover.", "patient_not_called")
            action_kind = "dispensed"
            references.update(
                tie, checklist=list(DISPENSE_CHECKLIST), received_by=command.received_by,
                receiver_name=name if command.received_by == Recipient.RELATIVE else None,
            )
    elif isinstance(command, RetryStage):
        if work.kind not in state.REVIEW_STAGES or work.blocked_reason not in state.RETRY_REASONS:
            raise ApiError(409, "Only current failed processing can be retried.", "invalid_transition")
        job = await session.get(models.CompileJob, work.compile_job_id)
        jobs.enqueue_retry(session, job, created_at=store.now())
        action_kind = "stage_retried"

    receipt = await record_action(session, encounter, user.user_id, action_kind, **references)
    if not await reconcile_encounter(session, encounter_id, emit=False):
        encounter.revision += 1
    if confirmation is not None:
        await checkpoints.decision_events(session, confirmation)
    await events.workflow_updated(session, patient_id=encounter.patient_id)
    return receipt
