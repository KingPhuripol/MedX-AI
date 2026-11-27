"""Project durable staff work from live jobs, signed decisions and encounter actions."""

import logging
from dataclasses import dataclass, replace
from uuid import uuid4

from medx_contracts import MedicationListKind, NodeStatus, StaffRole, TypeName
from medx_contracts.graph import GraphStatus
from medx_contracts.workflow import WorkKind, WorkStatus
from medx_graph.compiler import CHECKPOINT_ID, Stage
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from . import events, models, store

log = logging.getLogger(__name__)

ACTIVE = (WorkStatus.OPEN, WorkStatus.BLOCKED)
STAGE_WORK = {
    Stage.T1: (WorkKind.T1_REVIEW, StaffRole.NURSE),
    Stage.T2: (WorkKind.T2_REVIEW, StaffRole.DOCTOR),
    Stage.T3: (WorkKind.PHARMACY_REVIEW, StaffRole.PHARMACIST),
}
REVIEW_STAGES = {kind: stage for stage, (kind, _) in STAGE_WORK.items()}
REVIEW_OUTPUT = {
    Stage.T1: TypeName.DEPARTMENT_SUGGESTION,
    Stage.T2: TypeName.CARE_SUGGESTION,
    Stage.T3: TypeName.MEDICATION_ISSUES,
}
RETRY_REASONS = frozenset({"compile_failed", "graph_failed", "review_output_missing"})


@dataclass
class Attempt:
    job: models.CompileJob
    graph: models.Graph | None
    run: models.NodeRunRow | None
    has_decision: bool
    outputs: frozenset[str]

    @property
    def blocked_reason(self) -> str | None:
        if self.job.status == "failed":
            return "compile_failed"
        if self.graph is None:
            return "processing"
        if self.graph.status == GraphStatus.FAILED:
            return "graph_failed"
        if self.run is None or self.run.status != NodeStatus.WAITING_CONFIRMATION:
            return "processing"
        stage = Stage(self.job.stage)
        if REVIEW_OUTPUT[stage] in self.outputs or (
            stage != Stage.T3 and TypeName.ABSTENTION in self.outputs
        ):
            return None
        return "review_output_missing"


@dataclass(frozen=True)
class Work:
    kind: WorkKind
    owner_role: StaffRole
    blocked_reason: str | None = None
    assignee_id: str | None = None
    compile_job_id: int | None = None
    graph_id: str | None = None
    checkpoint_node_id: str | None = None
    order_item_id: str | None = None
    trigger_seq: int | None = None

    @property
    def slot(self) -> tuple:
        return self.kind, self.order_item_id


async def active_orders(session: AsyncSession, encounter: models.Encounter) -> dict[str, models.DataItem]:
    item = models.DataItem
    rows = list(await session.scalars(
        select(item).where(
            item.patient_id == encounter.patient_id,
            item.encounter_id == encounter.encounter_id,
            item.data_type == TypeName.MEDICATION_LIST,
            item.payload["list_kind"].astext == MedicationListKind.NEW_ORDER,
        )
    ))
    replaced = {row.payload.get("supersedes_item_id") for row in rows}
    return {row.item_id: row for row in rows if row.item_id not in replaced}


async def actions(session: AsyncSession, encounter: models.Encounter) -> list[models.EncounterAction]:
    return list(await session.scalars(
        select(models.EncounterAction).where(models.EncounterAction.encounter_id == encounter.encounter_id)
        .order_by(models.EncounterAction.created_at, models.EncounterAction.action_id)
    ))


def outstanding_holds(history: list[models.EncounterAction]) -> dict[str, models.EncounterAction]:
    resolved = {action.related_action_id for action in history if action.kind == "order_revised"}
    return {
        action.order_item_id: action for action in history
        if action.kind == "hold_prescription" and action.action_id not in resolved
    }


async def _load_attempt(session: AsyncSession, job: models.CompileJob) -> Attempt:
    stage = Stage(job.stage)
    graph = await session.get(models.Graph, job.graph_id, populate_existing=True)
    node_key = (job.graph_id, CHECKPOINT_ID[stage])
    run = await session.get(models.NodeRunRow, node_key, populate_existing=True) if graph is not None else None
    output_types = frozenset()
    if run is not None and run.status == NodeStatus.WAITING_CONFIRMATION:
        source_id = "pharma" if stage == Stage.T3 else "reasoning"
        source = await session.get(models.NodeRunRow, (job.graph_id, source_id), populate_existing=True)
        if source is not None and source.output_ids:
            output_types = frozenset(await session.scalars(
                select(models.Output.output_type).where(models.Output.output_id.in_(source.output_ids))
            ))
    decided = run is not None and await session.get(models.CheckpointDecision, node_key) is not None
    return Attempt(job, graph, run, decided, output_types)


async def attempts(session: AsyncSession, encounter_id: str) -> dict[Stage, Attempt]:
    j = models.CompileJob
    rank = select(
        j.id, func.row_number().over(
            partition_by=j.stage, order_by=(j.trigger_seq.desc(), j.run_number.desc(), j.id.desc())
        ).label("rank"),
    ).where(j.managed_encounter_id == encounter_id).subquery()
    jobs = await session.scalars(select(j).join(rank, rank.c.id == j.id).where(rank.c.rank == 1).order_by(j.stage))
    return {Stage(job.stage): await _load_attempt(session, job) for job in jobs}


async def previous_review(session: AsyncSession, latest: Attempt) -> Attempt | None:
    """Find a readable review even when the newest attempt is queued or has failed."""
    if latest.has_decision or latest.blocked_reason is None:
        return latest
    j, r = models.CompileJob, models.NodeRunRow
    stage = Stage(latest.job.stage)
    jobs = await session.scalars(
        select(j).join(r, r.graph_id == j.graph_id).where(
            j.managed_encounter_id == latest.job.managed_encounter_id, j.stage == stage,
            j.id != latest.job.id, r.node_id == CHECKPOINT_ID[stage],
            r.status.in_((NodeStatus.WAITING_CONFIRMATION, NodeStatus.DONE)),
        ).order_by(j.trigger_seq.desc(), j.run_number.desc(), j.id.desc())
    )
    for job in jobs:
        candidate = await _load_attempt(session, job)
        if candidate.has_decision or candidate.blocked_reason is None:
            return candidate
    return None


def _review(stage: Stage, attempt: Attempt) -> Work:
    kind, role = STAGE_WORK[stage]
    return Work(
        kind, role, attempt.blocked_reason, compile_job_id=attempt.job.id,
        graph_id=attempt.graph.graph_id if attempt.graph is not None else None,
        checkpoint_node_id=attempt.run.node_id if attempt.run is not None else None,
        trigger_seq=attempt.job.trigger_seq,
    )


async def _desired(session: AsyncSession, encounter: models.Encounter) -> list[Work]:
    latest = await attempts(session, encounter.encounter_id)
    history = await actions(session, encounter)
    orders = await active_orders(session, encounter)
    holds = outstanding_holds(history)
    handoff = next((a for a in reversed(history) if a.kind == "nurse_handoff"), None)
    closed = any(a.kind == "completed_no_medication" for a in history)

    desired = []
    if Stage.T1 not in latest and encounter.retired_at is None:
        desired.append(Work(WorkKind.INTAKE, StaffRole.NURSE))
    for stage, attempt in latest.items():
        if attempt.has_decision:
            continue
        review = _review(stage, attempt)
        if stage == Stage.T3 and holds and review.blocked_reason is None:
            review = replace(review, blocked_reason="active_hold")
        desired.append(review)
    if handoff is not None and not orders and not closed:
        reason = None
        if Stage.T1 in latest and not latest[Stage.T1].has_decision:
            reason = "nurse_review_pending"
        elif Stage.T2 in latest and not latest[Stage.T2].has_decision:
            reason = "doctor_review_pending"
        t2 = latest.get(Stage.T2)
        desired.append(Work(
            WorkKind.DOCTOR_CONSULT, StaffRole.DOCTOR, reason,
            graph_id=t2.job.graph_id if t2 and t2.has_decision else handoff.graph_id,
            checkpoint_node_id=CHECKPOINT_ID[Stage.T2] if t2 and t2.has_decision else handoff.checkpoint_node_id,
        ))
    for order_id, hold in holds.items():
        order = orders.get(order_id)
        if order is None:
            continue
        doctor_id = order.payload.get("ordered_by")
        doctor = await session.get(models.User, doctor_id) if doctor_id else None
        assigned = doctor is not None and doctor.active and doctor.role == StaffRole.DOCTOR
        desired.append(Work(
            WorkKind.ORDER_REVISION, StaffRole.DOCTOR, None if assigned else "prescriber_unavailable",
            assignee_id=doctor.user_id if assigned else None, graph_id=hold.graph_id,
            checkpoint_node_id=hold.checkpoint_node_id, order_item_id=order_id,
        ))
    return desired


def _same_target(work: models.WorkItem, desired: Work) -> bool:
    # A compile job keeps its task as it goes from queued to a saved graph. A new attempt
    # creates new work, even for the same trigger. Consult work likewise follows its basis.
    if desired.compile_job_id is not None:
        return work.compile_job_id == desired.compile_job_id
    return (work.graph_id, work.order_item_id) == (desired.graph_id, desired.order_item_id)


async def reconcile_encounter(session: AsyncSession, encounter_id: str, *, emit: bool = True) -> bool:
    """Recompute one encounter under its patient's write lock. The caller commits."""
    encounter = await session.get(models.Encounter, encounter_id)
    if encounter is None:
        return False
    desired = {spec.slot: spec for spec in await _desired(session, encounter)}
    w = models.WorkItem
    current = await session.scalars(select(w).where(w.encounter_id == encounter_id, w.status.in_(ACTIVE)))
    changed = False
    now = store.now()
    for work in current:
        spec = desired.get((work.kind, work.order_item_id))
        if spec is None or not _same_target(work, spec):
            work.status = WorkStatus.COMPLETED if spec is None else WorkStatus.SUPERSEDED
            work.blocked_reason = None
        else:
            del desired[spec.slot]
            status = WorkStatus.BLOCKED if spec.blocked_reason else WorkStatus.OPEN
            if (
                (work.status, work.blocked_reason, work.assignee_id, work.graph_id, work.checkpoint_node_id)
                == (status, spec.blocked_reason, spec.assignee_id, spec.graph_id, spec.checkpoint_node_id)
            ):
                continue
            work.status, work.blocked_reason, work.assignee_id = status, spec.blocked_reason, spec.assignee_id
            work.graph_id, work.checkpoint_node_id = spec.graph_id, spec.checkpoint_node_id
        work.revision += 1
        work.updated_at = now
        changed = True

    if desired:
        await session.flush()  # retire the previous active slot before inserting its replacement
        for spec in desired.values():
            session.add(models.WorkItem(
                work_item_id=f"w-{uuid4().hex}", encounter_id=encounter_id, kind=spec.kind,
                owner_role=spec.owner_role, assignee_id=spec.assignee_id,
                status=WorkStatus.BLOCKED if spec.blocked_reason else WorkStatus.OPEN,
                blocked_reason=spec.blocked_reason, compile_job_id=spec.compile_job_id,
                graph_id=spec.graph_id, checkpoint_node_id=spec.checkpoint_node_id,
                order_item_id=spec.order_item_id, trigger_seq=spec.trigger_seq, created_at=now, updated_at=now,
            ))
        changed = True
    if changed:
        encounter.revision += 1
        if emit:
            await events.workflow_updated(session, patient_id=encounter.patient_id)
    return changed


async def reconcile_workflows(sessionmaker, *, after_id: str = "", limit: int = 100) -> str:
    """Repair one page under patient locks. Return the cursor for the next periodic pass."""
    e = models.Encounter
    async with sessionmaker() as session:
        rows = (await session.execute(
            select(e.encounter_id, e.patient_id).where(e.encounter_id > after_id)
            .order_by(e.encounter_id).limit(limit)
        )).all()
    for encounter_id, patient_id in rows:
        try:
            async with sessionmaker.begin() as session:
                if await store.try_lock_patient(session, patient_id):
                    await reconcile_encounter(session, encounter_id)
        except Exception as error:  # noqa: BLE001 - one broken projection must not starve later encounters
            log.warning("Could not reconcile encounter %s (%s)", encounter_id, type(error).__name__)
    return rows[-1].encounter_id if len(rows) == limit else ""
