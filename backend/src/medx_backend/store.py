"""Converting between contract objects and table rows, plus small shared queries.

Every payload is validated with the contract type when it is read back, so a bad row fails loudly
instead of reaching the dashboard.
"""

from datetime import UTC, datetime
from typing import Any

from medx_contracts import CaseGraph, NodeOutput, NodeRun, PatientDataItem
from pydantic import TypeAdapter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from . import models
from .errors import not_found

ITEM: TypeAdapter = TypeAdapter(PatientDataItem)
OUTPUT: TypeAdapter = TypeAdapter(NodeOutput)


def now() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------- data items


def item_row(
    item: Any,
    *,
    request_hash: str,
    author_id: str | None,
    created_at: datetime,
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
