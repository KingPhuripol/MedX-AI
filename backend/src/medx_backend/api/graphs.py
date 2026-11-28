"""Reading graphs, their runs and outputs, and their Snapshot; Regenerate (S1-R68)."""

from fastapi import APIRouter, Depends, Request
from medx_contracts import NodeKind, Snapshot
from medx_contracts.api import GraphDetail, GraphSummary, RegenerateRequest
from medx_graph import CompileError, GraphIdentity, compile_regeneration
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import models, store
from ..db import get_session
from ..deps import require
from ..errors import COMMON, ApiError, not_found, responses
from ..permissions import Action
from ..runtime import jobs

router = APIRouter(tags=["graphs"])

_reader = require(Action.READ_PATIENT)


def summary(row: models.Graph) -> GraphSummary:
    return GraphSummary(
        graph_id=row.graph_id,
        version=row.version,
        reason=row.reason,
        status=row.status,
        assessment_time=row.assessment_time,
        created_at=row.created_at,
        encounter_id=row.encounter_id,
        experiment=row.experiment,
    )


async def _graph(session: AsyncSession, graph_id: str) -> models.Graph:
    """The graph, or a 404 that says why: `graph_pending` while its compile job (the `graph_id` that
    POST /items returned) waits or runs, `compile_failed` with the Compiler's problems if it failed."""
    row = await session.get(models.Graph, graph_id)
    if row is not None:
        return row
    job = await session.scalar(select(models.CompileJob).where(models.CompileJob.graph_id == graph_id))
    if job is not None and job.status == "failed":
        raise ApiError(404, f"graph {graph_id!r} failed to compile: {job.error or 'unknown error'}", "compile_failed")
    if job is not None and job.status == "pending":
        raise ApiError(404, f"graph {graph_id!r} is not compiled yet; it appears with a graph_compiled event",
                       "graph_pending")
    raise not_found("graph", graph_id)


@router.get("/patients/{patient_id}/graphs", response_model=list[GraphSummary], responses=COMMON)
async def list_graphs(
    patient_id: str, _: models.User = Depends(_reader), session: AsyncSession = Depends(get_session)
):
    await store.get_patient(session, patient_id)
    rows = await session.scalars(
        select(models.Graph).where(models.Graph.patient_id == patient_id).order_by(models.Graph.created_at)
    )
    return [summary(r) for r in rows]


@router.get("/graphs/{graph_id}", response_model=GraphDetail, responses=COMMON)
async def get_graph(graph_id: str, _: models.User = Depends(_reader), session: AsyncSession = Depends(get_session)):
    row = await _graph(session, graph_id)
    graph = store.load_graph(row)
    order = {n.node_id: i for i, n in enumerate(graph.nodes)}
    runs = sorted(
        (await session.scalars(select(models.NodeRunRow).where(models.NodeRunRow.graph_id == graph_id))).all(),
        key=lambda r: order.get(r.node_id, len(order)),
    )
    by_node = await store.graph_outputs(session, runs)
    # Node outputs only. Staff edits are in the checkpoint's ConfirmedResult, not in the graph.
    outputs = [o for r in runs if graph.node(r.node_id).kind is not NodeKind.HUMAN_CHECKPOINT for o in by_node[r.node_id]]
    return GraphDetail(graph=graph, status=row.status, node_runs=[store.load_node_run(r) for r in runs], outputs=outputs)


@router.get(
    "/graphs/{graph_id}/snapshot",
    response_model=Snapshot,
    responses=COMMON,
    summary="The exact Snapshot the graph was compiled from (for Replay and audit)",
)
async def get_snapshot(
    graph_id: str, _: models.User = Depends(_reader), session: AsyncSession = Depends(get_session)
):
    return Snapshot.model_validate((await _graph(session, graph_id)).snapshot)


@router.post(
    "/graphs/{graph_id}/regenerate",
    response_model=GraphSummary,
    status_code=201,
    responses=responses(401, 403, 404, 422),
    summary="Build a new graph version with swapped Providers or removed Readers",
)
async def regenerate(
    graph_id: str,
    body: RegenerateRequest,
    request: Request,
    user: models.User = Depends(require(Action.REGENERATE)),
    session: AsyncSession = Depends(get_session),
):
    """Compile a child graph from the parent's exact Snapshot (medx_graph.compile_regeneration) and run it.

    Each Provider override must be the slot's default or an approved alternative in the runtime's
    ProviderProfile, with the same params; only Readers can be removed. The child is an experiment:
    its checkpoint stays out of the live queue and a decision on it never enters a live Snapshot.
    Problems are 422 `regenerate_invalid`, with every reason in `detail`.
    """
    parent_row = await _graph(session, graph_id)
    parent = store.load_graph(parent_row)
    snapshot = Snapshot.model_validate(parent_row.snapshot)
    identity = GraphIdentity(graph_id=jobs.new_graph_id(), created_at=store.now())
    try:
        child = compile_regeneration(parent, snapshot, body, request.app.state.graph_profile, identity)
    except CompileError as e:
        raise ApiError(422, "; ".join(e.problems), "regenerate_invalid") from e
    store.audit(
        session, actor_id=user.user_id, action="graph_regenerated", patient_id=child.patient_id,
        target_id=child.graph_id, parent_graph_id=parent.graph_id, reason=str(child.reason),
        overrides=sorted(body.provider_overrides), removed=list(body.remove_node_ids),
    )
    await jobs.save_graph(session, child, snapshot, experiment=True)
    await session.commit()
    runtime = request.app.state.runtime
    if runtime is not None:
        runtime.wake()
    row = await _graph(session, child.graph_id)
    return summary(row)
