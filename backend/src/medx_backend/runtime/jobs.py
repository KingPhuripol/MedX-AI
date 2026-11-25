"""Compile jobs: the Compiler's durable work queue, and the compile step itself.

A job is inserted in the same transaction as the data item that starts it (`enqueue`), so it can't
be lost when the wake-up hint (medx_backend.compile_trigger) fails or the process dies: the
runtime's periodic scan picks up every pending job. The job fixes:
- the stage (`medx_graph.select_stage` on the item; ConfirmedResults start nothing, DESIGN.md C4);
- the Snapshot cutoff: the trigger item's `seq` and its `available_at`. Items are numbered and
  committed in order under the patient's lock (`store.lock_patient`), so "seq <= trigger_seq" is
  exactly the items committed before the trigger, whatever their time stamps and whenever the
  runner gets to the job. `available_at <= cutoff` still leaves out items imported with a later
  availability time;
- the graph id, so a compile that is repeated after a crash can't make a second graph.

`compile_next` claims one job and compiles it in two transactions:
1. the claim (FOR UPDATE SKIP LOCKED, one job per patient at a time, in trigger_seq order) adds one
   to `attempts` and sets `not_before` to a short claim lease, and commits. A worker that dies or
   rolls back mid-compile therefore leaves a job no other worker retries until the lease (or the
   backoff written after a transient error) has passed;
2. the compile re-locks the job, builds the Snapshot at the stored cutoff, compiles, and saves the
   graph, its Snapshot, one pending node run per node and the `graph_compiled` event in one
   transaction with the job's new status.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from medx_contracts import (
    AllergyHistory,
    HomeMedicationReview,
    MedicationList,
    MedicationListKind,
    NodeStatus,
    Snapshot,
    TypeName,
)
from medx_contracts.graph import CaseGraph, GraphStatus
from medx_graph import CompileError, GraphIdentity, ProviderProfile, Stage, compile_graph, select_stage
from sqlalchemy import exists, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from .. import events, models, store

log = logging.getLogger("medx_backend.runtime.jobs")

PENDING, DONE, FAILED = "pending", "done", "failed"
MAX_ATTEMPTS = 5
"""Claims of one job (each counts, so a compile that keeps crashing its worker also ends); then the job fails."""
MAX_ERROR_CHARS = 4000
CLAIM_LEASE = timedelta(seconds=60)
"""How long a claimed job is hidden from other workers while it compiles."""


def retry_backoff(attempts: int) -> timedelta:
    """5 s, 10 s, 20 s ... capped at 5 minutes."""
    return timedelta(seconds=min(5 * 2 ** max(attempts - 1, 0), 300))


def new_graph_id() -> str:
    return f"g-{uuid4().hex}"


PHARMACY_REFRESH_TYPES = (HomeMedicationReview, AllergyHistory)
"""Items that change what the pharmacist must check: saving one refreshes T3 if the encounter has orders."""


async def pharmacy_refresh_stage(session: AsyncSession, item: Any) -> tuple[Stage, str | None] | None:
    """(T3, encounter) again when a home medication review or an allergy history arrives after orders.

    A home review counts only in its own encounter (the Compiler reads it there). An allergy history counts
    in every T3 of the patient, whatever visit it was recorded in, so it refreshes the patient's current
    encounter first, then its own. The new T3 makes any pending pharmacy review of that encounter stale
    (`checkpoints._stale_pharmacy_review`), so a pharmacist can't sign a report that misses it.
    """
    if not isinstance(item, PHARMACY_REFRESH_TYPES):
        return None
    candidates = [item.encounter_id]
    if isinstance(item, AllergyHistory):
        current = await session.scalar(
            select(models.Patient.encounter_id).where(models.Patient.patient_id == item.patient_id))
        candidates = list(dict.fromkeys([current, item.encounter_id]))
    orders = models.DataItem
    for encounter_id in candidates:
        has_orders = await session.scalar(select(exists().where(
            orders.patient_id == item.patient_id,
            orders.encounter_id.is_not_distinct_from(encounter_id),
            orders.available_at <= item.available_at,
            orders.data_type == TypeName.MEDICATION_LIST,
            orders.payload["list_kind"].astext == MedicationListKind.NEW_ORDER,
        )))
        if has_orders:
            return Stage.T3, encounter_id
    return None


def enqueue(
    session: AsyncSession, item: Any, *, seq: int, created_at: datetime,
    refresh: tuple[Stage, str | None] | None = None,
) -> models.CompileJob | None:
    """Add the compile job a newly saved item starts, if any, to the item's transaction. The caller commits.

    `seq` and `created_at` are the item row's; the caller holds the patient's lock (store.add_item_row).
    `refresh` is `pharmacy_refresh_stage()`'s answer: the stage and the encounter to compile instead.
    """
    stage, encounter_id = refresh or (select_stage(item), item.encounter_id)
    if stage is None:
        return None
    job = models.CompileJob(
        patient_id=item.patient_id,
        encounter_id=encounter_id,
        trigger_item_id=item.item_id,
        stage=stage.value,
        cutoff=item.available_at,
        trigger_seq=seq,
        graph_id=new_graph_id(),
        status=PENDING,
        attempts=0,
        created_at=created_at,
    )
    session.add(job)
    return job


async def job_for_item(session: AsyncSession, item_id: str) -> models.CompileJob | None:
    return await session.scalar(
        select(models.CompileJob).where(models.CompileJob.trigger_item_id == item_id).order_by(models.CompileJob.id)
    )


# ---------------------------------------------------------------- Snapshot and saving a graph


async def build_snapshot(
    session: AsyncSession, patient_id: str, encounter_id: str | None, cutoff: datetime, max_seq: int
) -> Snapshot:
    """The patient's items saved up to `max_seq` (the trigger's seq) and available at `cutoff`.

    ConfirmedResults of experiment graphs (Regenerate / Ablation) are left out: an experiment's
    review never becomes live patient data.
    """
    d = models.DataItem
    rows = await session.scalars(
        select(d)
        .where(d.patient_id == patient_id, d.seq <= max_seq, d.available_at <= cutoff, store.live_items(d))
        .order_by(d.available_at, d.item_id)
    )
    return Snapshot(
        patient_id=patient_id, encounter_id=encounter_id, assessment_time=cutoff, items=[store.load_item(r) for r in rows]
    )


async def save_graph(session: AsyncSession, graph: CaseGraph, snapshot: Snapshot, *, experiment: bool = False) -> None:
    """The graph, its Snapshot, one pending run per node and `graph_compiled`. Call last; the caller commits."""
    session.add(store.graph_row(graph, snapshot, status=GraphStatus.COMPILED, experiment=experiment))
    await session.flush()  # the graph row before the runs that point to it
    for node in graph.nodes:
        session.add(models.NodeRunRow(graph_id=graph.graph_id, node_id=node.node_id, status=NodeStatus.PENDING,
                                      output_ids=[], gateway_call_ids=[]))
    if experiment:
        await session.flush()  # no live event for an experiment graph (docs/api/events.md)
    else:
        await events.graph_compiled(session, patient_id=graph.patient_id, graph_id=graph.graph_id)


# ---------------------------------------------------------------- compile step


@dataclass(frozen=True)
class Compiled:
    job_id: int
    graph_id: str
    status: str
    """done (the graph exists), failed (CompileError, or too many transient errors) or pending (retry later)."""


def _ready():
    """Pending jobs that may be claimed: past their lease or backoff, with no earlier pending job of the patient."""
    j, k = models.CompileJob, aliased(models.CompileJob)
    earlier = exists(select(k.id).where(k.patient_id == j.patient_id, k.status == PENDING,
                                        k.trigger_seq < j.trigger_seq))
    return (j.status == PENDING, or_(j.not_before.is_(None), j.not_before <= func.clock_timestamp()), ~earlier)


async def _claim(sessionmaker: async_sessionmaker[AsyncSession]) -> Compiled | None:
    """Claim the oldest ready job: count the attempt and hide it for CLAIM_LEASE, committed at once.

    Returns the job as pending (to compile now), or as failed when its attempts are used up (its
    earlier workers died or kept failing).
    """
    j = models.CompileJob
    async with sessionmaker() as session, session.begin():
        job = await session.scalar(
            select(j).where(*_ready()).order_by(j.id).limit(1).with_for_update(skip_locked=True, of=j)
        )
        if job is None:
            return None
        if job.attempts >= MAX_ATTEMPTS:
            job.status, job.finished_at = FAILED, store.now()
            job.error = f"gave up after {job.attempts} attempts (the compile never finished)"
            store.audit(session, actor_id=None, action="compile_failed", patient_id=job.patient_id,
                        target_id=job.trigger_item_id, stage=job.stage, graph_id=job.graph_id)
            return Compiled(job.id, job.graph_id, FAILED)
        await session.execute(
            update(j).where(j.id == job.id)
            .values(attempts=j.attempts + 1, not_before=func.clock_timestamp() + CLAIM_LEASE)
        )
        return Compiled(job.id, job.graph_id, PENDING)


async def compile_next(sessionmaker: async_sessionmaker[AsyncSession], profile: ProviderProfile) -> Compiled | None:
    """Claim and compile the oldest ready job. None when no job is ready.

    Per patient, jobs run one at a time and in trigger_seq order: a job waits while an earlier
    pending job of the same patient exists, even one that is claimed or backing off. An earlier
    job can't commit after a later one (the patient's lock orders item commits), and an advisory
    lock per patient backs this up.
    """
    claimed = await _claim(sessionmaker)
    if claimed is None or claimed.status != PENDING:
        return claimed
    job_id, graph_id = claimed.job_id, claimed.graph_id
    async with sessionmaker() as session:
        try:
            job = await session.scalar(
                select(models.CompileJob).where(models.CompileJob.id == job_id).with_for_update()
            )
            if job is None or job.status != PENDING:
                await session.rollback()
                return Compiled(job_id, graph_id, job.status if job is not None else FAILED)
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": f"medx-compile:{job.patient_id}"}
            )
            snapshot = await build_snapshot(session, job.patient_id, job.encounter_id, job.cutoff, job.trigger_seq)
            stage = Stage(job.stage)
            # A refresh (home review or allergy history) reviews every active order; an order reviews itself.
            order_trigger = any(
                isinstance(item, MedicationList) and item.item_id == job.trigger_item_id
                for item in snapshot.items
            )
            try:
                graph = compile_graph(
                    snapshot, stage, profile, GraphIdentity(graph_id=job.graph_id, created_at=store.now()),
                    order_item_ids=[job.trigger_item_id] if stage is Stage.T3 and order_trigger else None,
                )
            except CompileError as e:
                # A visible failure, not a silent skip: the job keeps the problems and the audit log records it.
                log.warning("compile job %s failed: %d problem(s)", job_id, len(e.problems))
                job.status, job.error, job.finished_at = FAILED, "; ".join(e.problems)[:MAX_ERROR_CHARS], store.now()
                store.audit(session, actor_id=None, action="compile_failed", patient_id=job.patient_id,
                            target_id=job.trigger_item_id, stage=job.stage, graph_id=job.graph_id)
                await session.commit()
                return Compiled(job_id, graph_id, FAILED)
            job.status, job.finished_at = DONE, store.now()
            await save_graph(session, graph, snapshot)
            await session.commit()
            return Compiled(job_id, graph_id, DONE)
        except Exception as e:  # noqa: BLE001 - a transient error (database, timeout): back off and try again
            await session.rollback()
            log.warning("compile job %s hit %s; will retry", job_id, type(e).__name__)
            return await _retry_later(sessionmaker, job_id, graph_id, e)


async def _retry_later(sessionmaker, job_id: int, graph_id: str, error: Exception) -> Compiled:
    """The claim already counted the attempt: set the backoff, or fail the job after MAX_ATTEMPTS."""
    j = models.CompileJob
    async with sessionmaker() as session:
        attempts = await session.scalar(select(j.attempts).where(j.id == job_id, j.status == PENDING))
        status = PENDING
        if attempts is not None and attempts >= MAX_ATTEMPTS:
            await session.execute(update(j).where(j.id == job_id, j.status == PENDING).values(
                status=FAILED, error=f"gave up after {attempts} attempts ({type(error).__name__})",
                finished_at=store.now()))
            status = FAILED
        elif attempts is not None:
            await session.execute(update(j).where(j.id == job_id, j.status == PENDING).values(
                not_before=func.clock_timestamp() + retry_backoff(attempts)))
        await session.commit()
    return Compiled(job_id, graph_id, status)
