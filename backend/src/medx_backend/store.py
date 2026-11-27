"""Converting between contract objects and table rows, plus small shared queries.

Every payload is validated with the contract type when it is read back, so a bad row fails loudly
instead of reaching the dashboard.
"""

from datetime import UTC, datetime
from typing import Any

from medx_contracts import CaseGraph, NodeKind, NodeOutput, NodeRun, PatientDataItem, Snapshot, TypeName
from pydantic import TypeAdapter
from sqlalchemy import ColumnElement, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from . import models
from .errors import not_found

ITEM: TypeAdapter = TypeAdapter(PatientDataItem)
OUTPUT: TypeAdapter = TypeAdapter(NodeOutput)


def now() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------- data items


async def lock_patient(session: AsyncSession, patient_id: str) -> None:
    """Take the patient's write lock until the transaction ends.

    Every transaction that writes a patient's data items (POST items, voice results, checkpoint
    decisions and their staff edits, the seed) takes it before it stamps or numbers anything, and
    the compile job is written in that same transaction. So a patient's items commit in `seq` order,
    and a compile job's Snapshot (items with seq <= the trigger's) never depends on commit timing.
    Re-entrant within one transaction.
    """
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": f"medx-patient:{patient_id}"}
    )


async def try_lock_patient(session: AsyncSession, patient_id: str) -> bool:
    """Take the same write lock only if it is immediately available to periodic repair."""
    return bool(await session.scalar(
        text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": f"medx-patient:{patient_id}"}
    ))


async def next_item_seq(session: AsyncSession, patient_id: str) -> int:
    """The next per-patient item seq. Call with the patient's lock held (`lock_patient`)."""
    d = models.DataItem
    return await session.scalar(select(func.coalesce(func.max(d.seq), 0) + 1).where(d.patient_id == patient_id))


async def add_item_row(
    session: AsyncSession,
    item: Any,
    *,
    request_hash: str,
    author_id: str | None,
    created_at: datetime,
    author_service_id: str | None = None,
) -> models.DataItem:
    """Lock the patient, number the item and add its row. The caller commits."""
    await lock_patient(session, item.patient_id)
    row = item_row(
        item, request_hash=request_hash, author_id=author_id, created_at=created_at,
        author_service_id=author_service_id, seq=await next_item_seq(session, item.patient_id),
    )
    session.add(row)
    return row


def live_items(d: type[models.DataItem] = models.DataItem) -> ColumnElement[bool]:
    """A filter that leaves out the ConfirmedResults of experiment graphs (Regenerate / Ablation).

    An experiment's review is not live patient data: it stays out of Snapshots, the timeline, the
    confirmation log and the queue. Those items are still in `data_items` (append-only).
    """
    experiments = select(models.Graph.graph_id).where(models.Graph.experiment)
    return ~((d.data_type == str(TypeName.CONFIRMED_RESULT)) & d.payload["graph_id"].astext.in_(experiments))


def item_row(
    item: Any,
    *,
    request_hash: str,
    author_id: str | None,
    created_at: datetime,
    seq: int,
    author_service_id: str | None = None,
) -> models.DataItem:
    return models.DataItem(
        item_id=item.item_id,
        patient_id=item.patient_id,
        encounter_id=item.encounter_id,
        data_type=str(item.data_type),
        source_kind=str(item.source.kind),
        data_policy=str(item.data_policy),
        event_time=item.event_time,
        available_at=item.available_at,
        payload=ITEM.dump_python(item, mode="json"),
        request_hash=request_hash,
        author_id=author_id,
        author_service_id=author_service_id,
        created_at=created_at,
        seq=seq,
    )


def load_item(row: models.DataItem) -> Any:
    return ITEM.validate_python(row.payload)


# ---------------------------------------------------------------- outputs


def output_row(out: Any, *, origin: str, created_at: datetime, cache_key: str | None = None) -> models.Output:
    return models.Output(
        output_id=out.output_id,
        graph_id=out.graph_id,
        node_id=out.node_id,
        output_type=str(out.output_type),
        data_policy=str(out.data_policy),
        produced_at=out.produced_at,
        origin=origin,
        cache_key=cache_key,
        payload=OUTPUT.dump_python(out, mode="json"),
        created_at=created_at,
    )


def load_output(row: models.Output) -> Any:
    return OUTPUT.validate_python(row.payload)


# ---------------------------------------------------------------- graphs


def reviewer_role(graph: CaseGraph) -> str | None:
    """The reviewer of the graph's Human Checkpoint (a stage graph has exactly one)."""
    role = next((n.reviewer_role for n in graph.nodes if n.kind is NodeKind.HUMAN_CHECKPOINT), None)
    return str(role) if role is not None else None


def graph_row(
    graph: CaseGraph, snapshot: Snapshot, *, status: str, experiment: bool = False
) -> models.Graph:
    return models.Graph(
        graph_id=graph.graph_id,
        patient_id=graph.patient_id,
        encounter_id=graph.encounter_id,
        version=graph.version,
        parent_graph_id=graph.parent_graph_id,
        reason=str(graph.reason),
        status=str(status),
        assessment_time=graph.assessment_time,
        snapshot_hash=graph.snapshot_hash,
        graph=graph.model_dump(mode="json"),
        snapshot=snapshot.model_dump(mode="json"),
        created_at=graph.created_at,
        reviewer_role=reviewer_role(graph),
        experiment=experiment,
    )


def load_graph(row: models.Graph) -> CaseGraph:
    return CaseGraph.model_validate(row.graph)


def load_node_run(row: models.NodeRunRow) -> NodeRun:
    return NodeRun(
        graph_id=row.graph_id,
        node_id=row.node_id,
        status=row.status,
        cache_key=row.cache_key,
        output_ids=list(row.output_ids or []),
        gateway_call_ids=list(row.gateway_call_ids or []),
        started_at=row.started_at,
        finished_at=row.finished_at,
        error=row.error,
    )


async def graph_outputs(session: AsyncSession, runs: list[models.NodeRunRow]) -> dict[str, list[Any]]:
    """Outputs per node_id, found through node_runs.output_ids.

    Not through outputs.graph_id: a Regenerate graph reuses cached outputs whose graph_id is the
    earlier graph's.
    """
    return outputs_by_node(runs, await outputs_by_id(session, runs))


async def outputs_by_id(session: AsyncSession, runs: list[models.NodeRunRow]) -> dict[str, Any]:
    """Every output the runs point to, by output_id, in one query. The runs may span several graphs."""
    wanted = {oid for r in runs for oid in (r.output_ids or [])}
    if not wanted:
        return {}
    rows = (await session.scalars(select(models.Output).where(models.Output.output_id.in_(wanted)))).all()
    return {row.output_id: load_output(row) for row in rows}


def outputs_by_node(runs: list[models.NodeRunRow], by_id: dict[str, Any]) -> dict[str, list[Any]]:
    """Outputs per node_id for the runs of one graph."""
    return {r.node_id: [by_id[o] for o in (r.output_ids or []) if o in by_id] for r in runs}


# ---------------------------------------------------------------- patients and audit


async def get_patient(session: AsyncSession, patient_id: str) -> models.Patient:
    patient = await session.get(models.Patient, patient_id)
    if patient is None:
        raise not_found("patient", patient_id)
    return patient


def actor_id(principal: models.User | models.ServiceAccount) -> str:
    """The id an audit entry records: a user_id, or a service_id for a service account."""
    return principal.service_id if isinstance(principal, models.ServiceAccount) else principal.user_id


def actor_detail(principal: models.User | models.ServiceAccount) -> dict[str, str]:
    """Extra audit detail that marks an action done by a service, not a person."""
    if isinstance(principal, models.ServiceAccount):
        return {"actor_kind": "service", "service_kind": principal.kind}
    return {}


def audit(
    session: AsyncSession,
    *,
    actor_id: str | None,
    action: str,
    patient_id: str | None = None,
    target_id: str | None = None,
    **detail: Any,
) -> None:
    """Record an action in the same transaction as the change itself."""
    session.add(
        models.AuditEntry(
            at=now(), actor_id=actor_id, action=action, patient_id=patient_id, target_id=target_id, detail=detail
        )
    )
