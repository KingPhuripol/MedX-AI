"""Reading graphs, their runs and outputs, and their Snapshot. Regenerate waits for the Compiler (S1-R65)."""

from fastapi import APIRouter, Depends
from medx_contracts import NodeKind, Snapshot
from medx_contracts.api import GraphDetail, GraphSummary, RegenerateRequest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import models, store
from ..db import get_session
from ..deps import require
from ..errors import COMMON, ApiError, not_found, responses
from ..permissions import Action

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
    )


async def _graph(session: AsyncSession, graph_id: str) -> models.Graph:
    row = await session.get(models.Graph, graph_id)
    if row is None:
        raise not_found("graph", graph_id)
    return row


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
    responses=responses(401, 403, 404, 501),
    summary="Build a new graph version with swapped Providers or removed Readers",
)
async def regenerate(
    graph_id: str,
    body: RegenerateRequest,
    _: models.User = Depends(require(Action.REGENERATE)),
    session: AsyncSession = Depends(get_session),
):
    await _graph(session, graph_id)
    raise ApiError(501, "Regenerate needs the Compiler (S1-R65), which isn't built yet", "not_implemented")
