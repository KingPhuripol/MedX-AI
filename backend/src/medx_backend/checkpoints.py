"""Human Checkpoints: what a reviewer sees, and saving their decision (S1-R64, DESIGN.md C1, C4, C5, C11).

A checkpoint is a HUMAN_CHECKPOINT node of a graph. What it shows is every output that
reaches it along an edge: the Reasoning or Pharma Agent results and the Red-flag Alerts.
Each one needs exactly one review. The decision is saved as a ConfirmedResult data item, with an
`item_added` and a `checkpoint_decided` event in the same transaction (none for an experiment graph:
its decision is not live data, see `decide`).

An edited output is stored under `edit_output_id(client id)`: `edit-` + the id the client sent. Node
outputs are always `o-...` (medx_graph.output_id_prefix), so an edit can never take the id a pending
node will generate, which would make that node's write fail on every retry.
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import uuid4

from medx_contracts import (
    CaseGraph,
    ConfirmedResult,
    Decision,
    NodeKind,
    NodeStatus,
    OutputReview,
    Source,
    SourceKind,
    StaffRole,
    TypeName,
)
from medx_contracts.api import Checkpoint, CheckpointStatus, DecisionRequest
from medx_contracts.common import most_restrictive, stable_hash
from medx_contracts.workflow import ReferralDepartment
from sqlalchemy import exists, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from . import events, models, permissions, store, workflow_state
from .errors import ApiError, not_found

# Node runs in these states are finished; a graph whose runs are all finished is completed. FAILED counts:
# a nurse can review the Alerts after Reasoning failed, and the reviewed graph must still complete.
FINISHED = {NodeStatus.DONE, NodeStatus.CACHED, NodeStatus.SKIPPED, NodeStatus.FAILED}

EDIT_PREFIX = "edit-"
MAX_OUTPUT_ID = 128
"""The outputs.output_id column length."""


def edit_output_id(client_id: str) -> str:
    """The stored id of a staff edit: the client's id in the `edit-` namespace (kept as is if already there)."""
    return client_id if client_id.startswith(EDIT_PREFIX) else EDIT_PREFIX + client_id


@dataclass
class View:
    """A checkpoint plus the rows it was built from."""

    checkpoint: Checkpoint
    graph: models.Graph
    run: models.NodeRunRow


def checkpoint_id(graph_id: str, node_id: str) -> str:
    return f"{graph_id}:{node_id}"


def split_id(cid: str) -> tuple[str, str]:
    graph_id, sep, node_id = cid.rpartition(":")
    if not sep or not graph_id or not node_id:
        raise not_found("checkpoint", cid)
    return graph_id, node_id


def shown_outputs(graph: CaseGraph, node_id: str, outputs_by_node: dict[str, list[Any]]) -> list[Any]:
    """Outputs that reach the checkpoint: for each incoming edge, the source node's outputs of the edge type."""
    shown: dict[str, Any] = {}
    for edge in graph.edges:
        if edge.target != node_id:
            continue
        for out in outputs_by_node.get(edge.source, []):
            if out.output_type == edge.type:
                shown.setdefault(out.output_id, out)
    return list(shown.values())


def _stale_pharmacy_review():
    """A pending live T3 review must cover the latest orders, home medication review and allergy history.

    T3 reads allergy histories from every visit, so an allergy saved after the review's trigger makes it
    stale whatever encounter either belongs to (the refresh compiles only the patient's current visit).
    """
    graph, job, item = models.Graph, models.CompileJob, models.DataItem
    origin = aliased(models.CompileJob)
    origin_seq = select(origin.trigger_seq).where(origin.graph_id == graph.graph_id).correlate(graph).scalar_subquery()
    return (
        ~graph.experiment
        & (graph.reviewer_role == StaffRole.PHARMACIST)
        & or_(
            exists().where(
                job.patient_id == graph.patient_id,
                job.encounter_id.is_not_distinct_from(graph.encounter_id),
                job.stage == "t3",
                or_(
                    (job.cutoff > graph.assessment_time) & (origin_seq.is_(None) | (job.trigger_seq > origin_seq)),
                    (job.cutoff == graph.assessment_time) & (job.trigger_seq > origin_seq),
                ),
            ),
            exists().where(
                item.patient_id == graph.patient_id,
                item.data_type == TypeName.ALLERGY_HISTORY.value,
                item.seq > origin_seq,
            ),
        )
    )


async def pharmacy_review_is_stale(session: AsyncSession, graph_id: str) -> bool:
    return bool(await session.scalar(select(models.Graph.graph_id).where(
        models.Graph.graph_id == graph_id, _stale_pharmacy_review(),
    )))


async def views(
    session: AsyncSession,
    *,
    status: CheckpointStatus | None = None,
    patient_id: str | None = None,
    graph_id: str | None = None,
    node_id: str | None = None,
    include_experiments: bool = False,
) -> list[View]:
    """Checkpoints that are waiting for a decision or already decided, oldest first.

    Checkpoints of experiment graphs (Regenerate / Ablation) are left out unless asked for: they are
    not part of the live review queue. They can still be read with their graph and decided by id.
    """
    q = (
        select(models.NodeRunRow, models.Graph, models.CheckpointDecision)
        .join(models.Graph, models.Graph.graph_id == models.NodeRunRow.graph_id)
        .outerjoin(
            models.CheckpointDecision,
            (models.CheckpointDecision.graph_id == models.NodeRunRow.graph_id)
            & (models.CheckpointDecision.node_id == models.NodeRunRow.node_id),
        )
    )
    if not include_experiments:
        q = q.where(~models.Graph.experiment)
    if patient_id is not None:
        q = q.where(models.Graph.patient_id == patient_id)
    if graph_id is not None:
        q = q.where(models.NodeRunRow.graph_id == graph_id)
    if node_id is not None:
        q = q.where(models.NodeRunRow.node_id == node_id)
    if status is CheckpointStatus.WAITING:
        q = q.where(models.NodeRunRow.status == NodeStatus.WAITING_CONFIRMATION, models.CheckpointDecision.node_id.is_(None))
    elif status is CheckpointStatus.DECIDED:
        q = q.where(models.CheckpointDecision.node_id.is_not(None))
    else:
        q = q.where(
            (models.NodeRunRow.status == NodeStatus.WAITING_CONFIRMATION) | models.CheckpointDecision.node_id.is_not(None)
        )
    q = q.where(models.CheckpointDecision.node_id.is_not(None) | ~_stale_pharmacy_review())
    # In managed visits only the current actionable work can be signed. Keep the old
    # graphs and decided checkpoints readable, including experiment results by ID.
    encounter, graph, run = models.Encounter, models.Graph, models.NodeRunRow
    managed = exists().where(encounter.encounter_id == graph.encounter_id, encounter.patient_id == graph.patient_id)
    current = workflow_state.actionable_review(graph.encounter_id, graph.graph_id, run.node_id)
    q = q.where(or_(models.CheckpointDecision.node_id.is_not(None), graph.experiment, ~managed, current))
    rows = (await session.execute(q.order_by(models.Graph.created_at, models.NodeRunRow.node_id))).all()
    if not rows:
        return []

    # Every run and output of the graphs involved, in two queries rather than two per graph.
    graph_ids = {graph_row.graph_id for _, graph_row, _ in rows}
    all_runs = (await session.scalars(select(models.NodeRunRow).where(models.NodeRunRow.graph_id.in_(graph_ids)))).all()
    by_id = await store.outputs_by_id(session, list(all_runs))
    runs_of: dict[str, list[models.NodeRunRow]] = defaultdict(list)
    for r in all_runs:
        runs_of[r.graph_id].append(r)

    result: list[View] = []
    graphs: dict[str, tuple[CaseGraph, dict[str, list[Any]]]] = {}
    for run, graph_row, decision in rows:
        if graph_row.graph_id not in graphs:
            graphs[graph_row.graph_id] = (
                store.load_graph(graph_row), store.outputs_by_node(runs_of[graph_row.graph_id], by_id)
            )
        graph, outputs_by_node = graphs[graph_row.graph_id]
        node = next((n for n in graph.nodes if n.node_id == run.node_id), None)
        if node is None or node.kind is not NodeKind.HUMAN_CHECKPOINT:
            continue
        shown = shown_outputs(graph, node.node_id, outputs_by_node)
        result.append(
            View(
                checkpoint=Checkpoint(
                    checkpoint_id=checkpoint_id(graph.graph_id, node.node_id),
                    graph_id=graph.graph_id,
                    node_id=node.node_id,
                    patient_id=graph.patient_id,
                    reviewer_role=node.reviewer_role,
                    status=CheckpointStatus.DECIDED if decision is not None else CheckpointStatus.WAITING,
                    outputs=shown,
                    alerts=[a for o in shown if o.output_type == TypeName.ALERTS for a in o.alerts],
                    created_at=run.started_at or graph_row.created_at,
                ),
                graph=graph_row,
                run=run,
            )
        )
    return result


def _final_output(original: Any, review, now: datetime, existing_ids: set[str]) -> Any:
    """The output staff accepted: the original for confirm, a checked new copy for edit, None for reject."""
    if review.decision is Decision.REJECT:
        return None
    if review.decision is Decision.EDIT and original.output_type == TypeName.ALERTS:
        # Red flags are mandatory (hard rule 3): staff confirm or reject the alerts, they cannot rewrite them.
        raise ApiError(422, "the Alerts output cannot be edited; confirm or reject it", "bad_edit")
    if review.decision is Decision.CONFIRM:
        if original.output_type == TypeName.DEPARTMENT_SUGGESTION and original.department not in set(ReferralDepartment):
            raise ApiError(
                422, f"department {original.department!r} is not a referral department; edit it to a valid one",
                "bad_edit",
            )
        return original
    edited = review.edited_output
    if edited.output_type != original.output_type:
        raise ApiError(
            422, f"edit of {original.output_id} must stay {original.output_type}, got {edited.output_type}", "bad_edit"
        )
    if (edited.graph_id, edited.node_id) != (original.graph_id, original.node_id):
        raise ApiError(422, f"edit of {original.output_id} must keep its graph_id and node_id", "bad_edit")
    if original.output_type == TypeName.DEPARTMENT_SUGGESTION and edited.department not in set(ReferralDepartment):
        # Staff pick from the referral table; the confirmed department becomes the handoff department.
        raise ApiError(422, f"edited department {edited.department!r} is not a referral department code", "bad_edit")
    new_id = edit_output_id(edited.output_id)
    if new_id in existing_ids:
        raise ApiError(409, f"output_id {new_id!r} already exists; an edit needs a new id", "id_conflict")
    # The server sets the id namespace, time and policy (C5). The edit is derived from the original, so it
    # keeps its policy.
    payload = store.OUTPUT.dump_python(edited, mode="json") | {
        "output_id": new_id,
        "produced_at": now.isoformat(),
        "data_policy": str(original.data_policy),
    }
    return store.OUTPUT.validate_python(payload)


async def save_decision(
    session: AsyncSession, cid: str, body: DecisionRequest, user: models.User, *, managed_pharmacy: bool = False,
) -> ConfirmedResult:
    """Write a decision so the caller can commit it with its workflow outcome."""
    from . import workflow

    graph_id, node_id = split_id(cid)

    graph_row = await session.get(models.Graph, graph_id)
    if graph_row is None:
        raise not_found("checkpoint", cid)
    # The patient's write lock first (a graph's patient never changes), then the checkpoint's run row so
    # two reviewers can't both pass the checks below. The ConfirmedResult is stamped after both.
    await store.lock_patient(session, graph_row.patient_id)
    await session.refresh(graph_row)
    run = await session.scalar(
        select(models.NodeRunRow)
        .where(models.NodeRunRow.graph_id == graph_id, models.NodeRunRow.node_id == node_id)
        .with_for_update()
    )
    if run is None:
        raise not_found("checkpoint", cid)
    graph = store.load_graph(graph_row)
    node = next((n for n in graph.nodes if n.node_id == node_id), None)
    if node is None or node.kind is not NodeKind.HUMAN_CHECKPOINT:
        raise not_found("checkpoint", cid)

    permissions.check_reviewer(user, node.reviewer_role)
    if await session.get(models.CheckpointDecision, (graph_id, node_id)) is not None:
        raise ApiError(409, "this checkpoint was already decided; the first decision wins", "already_decided")
    if run.status != NodeStatus.WAITING_CONFIRMATION:
        raise ApiError(409, f"checkpoint is not waiting for a decision (node is {run.status})", "not_waiting")
    if await pharmacy_review_is_stale(session, graph_id):
        raise ApiError(409, "Use the newer pharmacy report for this encounter.", "stale_pharmacy_review")

    if not graph_row.experiment:
        encounter = await workflow.encounter_for_patient(session, graph.patient_id, graph.encounter_id)
        if encounter is not None:
            if node.reviewer_role == StaffRole.PHARMACIST:
                if not managed_pharmacy:
                    raise ApiError(409, "Record pharmacy review through the encounter action.", "use_encounter_action")
            else:
                await workflow.verify_stage_review(session, encounter, graph_id, node_id, node.reviewer_role)

    all_runs = (await session.scalars(select(models.NodeRunRow).where(models.NodeRunRow.graph_id == graph_id))).all()
    shown = {o.output_id: o for o in shown_outputs(graph, node_id, await store.graph_outputs(session, list(all_runs)))}
    reviewed = {r.output_id: r for r in body.reviews}
    missing = sorted(set(shown) - set(reviewed))
    unknown = sorted(set(reviewed) - set(shown))
    if missing or unknown:
        parts = ([f"not reviewed: {missing}"] if missing else []) + ([f"not shown here: {unknown}"] if unknown else [])
        raise ApiError(422, "every output shown needs exactly one review; " + "; ".join(parts), "reviews_mismatch")

    now = store.now()
    edit_ids = [edit_output_id(r.edited_output.output_id) for r in body.reviews if r.edited_output is not None]
    if len(edit_ids) != len(set(edit_ids)):
        raise ApiError(422, "each edit needs its own new output_id", "bad_edit")
    if any(len(i) > MAX_OUTPUT_ID for i in edit_ids):
        raise ApiError(422, f"an edit's output_id must be at most {MAX_OUTPUT_ID - len(EDIT_PREFIX)} characters",
                       "bad_edit")
    existing = set(
        (await session.scalars(select(models.Output.output_id).where(models.Output.output_id.in_(edit_ids)))).all()
    ) if edit_ids else set()
    reviews: list[OutputReview] = []
    edits: list[Any] = []
    for oid, original in shown.items():
        final = _final_output(original, reviewed[oid], now, existing)
        if reviewed[oid].decision is Decision.EDIT:
            edits.append(final)
        reviews.append(
            OutputReview(
                output_id=oid, output_type=original.output_type, decision=reviewed[oid].decision, final_output=final
            )
        )

    confirmation = ConfirmedResult(
        item_id=f"cr-{uuid4().hex}",
        patient_id=graph.patient_id,
        encounter_id=graph.encounter_id,
        event_time=now,
        available_at=now,
        source=Source(kind=SourceKind.HUMAN_CHECKPOINT),
        # Most restrictive of everything reviewed, rejections included (C5).
        data_policy=most_restrictive([o.data_policy for o in shown.values()]),
        graph_id=graph.graph_id,
        checkpoint_node_id=node_id,
        actor_id=user.user_id,
        actor_role=StaffRole(user.role),
        reviews=reviews,
        comment=body.comment,
    )

    await store.add_item_row(
        session, confirmation, request_hash=stable_hash(confirmation), author_id=user.user_id, created_at=now
    )
    for out in edits:
        session.add(store.output_row(out, origin="staff_edit", created_at=now))
    # Flush the item before the decision row that points to it. Another patient
    # may have used the same global edited output ID after the check above.
    try:
        await session.flush()
    except IntegrityError as error:
        constraint = getattr(error.orig.__cause__, "constraint_name", None)
        if constraint in {"pk_outputs", "outputs_pkey"}:
            raise ApiError(409, "an edited output_id is already used; give the edit a new id", "id_conflict") from error
        raise
    session.add(
        models.CheckpointDecision(
            graph_id=graph_id, node_id=node_id, confirmation_item_id=confirmation.item_id, actor_id=user.user_id,
            decided_at=now,
        )
    )
    run.status = NodeStatus.DONE
    run.finished_at = now
    if all(r.status in FINISHED for r in all_runs):
        graph_row.status = "completed"
    store.audit(
        session,
        actor_id=user.user_id,
        action="checkpoint_decided",
        patient_id=graph.patient_id,
        target_id=cid,
        confirmation_item_id=confirmation.item_id,
        decisions={r.output_id: str(r.decision) for r in reviews},
    )
    try:
        await session.flush()
    except IntegrityError as error:
        constraint = getattr(error.orig.__cause__, "constraint_name", None)
        if constraint in {"pk_checkpoint_decisions", "checkpoint_decisions_pkey"}:
            raise ApiError(409, "this checkpoint was already decided; the first decision wins", "already_decided") from error
        raise
    return confirmation


async def decision_events(session: AsyncSession, confirmation: ConfirmedResult) -> None:
    graph = await session.get(models.Graph, confirmation.graph_id)
    if not graph.experiment:
        await events.item_added(session, confirmation)
        await events.checkpoint_decided(
            session, patient_id=graph.patient_id, graph_id=graph.graph_id, node_id=confirmation.checkpoint_node_id,
            item_id=confirmation.item_id,
        )


async def decide(session: AsyncSession, cid: str, body: DecisionRequest, user: models.User) -> ConfirmedResult:
    """Save a review and its managed handoff, if any, in one transaction."""
    from . import workflow

    graph_id, node_id = split_id(cid)
    confirmation = await save_decision(session, cid, body, user)
    graph_row = await session.get(models.Graph, graph_id)
    encounter = None
    if not graph_row.experiment:
        encounter = await workflow.encounter_for_patient(
            session, confirmation.patient_id, confirmation.encounter_id,
        )
    if encounter is not None:
        department = next((output.department for output in confirmation.accepted()
                           if output.output_type == TypeName.DEPARTMENT_SUGGESTION), None)
        if confirmation.actor_role == StaffRole.NURSE and department is not None:
            await workflow.record_action(
                session, encounter, user.user_id, "nurse_handoff", graph_id=graph_id,
                checkpoint_node_id=node_id, confirmation_item_id=confirmation.item_id,
                department=department, handoff_source="checkpoint",
            )
        await workflow.reconcile_encounter(session, encounter.encounter_id, emit=False)
    await decision_events(session, confirmation)
    if encounter is not None:
        await events.workflow_updated(session, patient_id=confirmation.patient_id)
    await session.commit()
    return confirmation
