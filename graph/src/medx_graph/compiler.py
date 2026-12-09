"""Case Graph Compiler (S1-R65) and Regenerate compile (S1-R68).

Proposal 3.2.2: Snapshot -> select nodes -> assign Providers -> wire by type -> validate.
Everything here is a pure function: no I/O, no clock, no model. The same Snapshot, stage,
profile and identity always give the same graph.

- `select_stage(item)` says which stage a new data item starts (or None).
- `compile_graph(snapshot, stage, profile, identity)` builds one stage graph from a fixed
  template per stage. The Node Library decides which connections are legal; the template
  decides which are intended.
- `compile_regeneration(parent, snapshot, request, profile, identity)` builds the child graph
  for a RegenerateRequest (Provider swap and/or Reader removal).
- `validate_graph(graph, snapshot)` is `check_graph()` plus this package's own checks.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime
from enum import StrEnum

from medx_contracts.api import RegenerateRequest
from medx_contracts.common import Contract, StaffRole, TypeName
from medx_contracts.data import (
    AllergyHistory,
    AllergyStatus,
    ClinicalText,
    HomeMedicationReview,
    MedicationList,
    MedicationListKind,
    TextKind,
)
from medx_contracts.graph import CaseGraph, Edge, GraphNode, GraphReason, ProviderRef, check_graph
from medx_contracts.nodes import NODE_LIBRARY, NodeKind, ProviderKind, ReasoningTask, produces
from medx_contracts.snapshot import Snapshot
from pydantic import Field, model_validator

from .nodes import red_flag_symptoms


class CompileError(ValueError):
    """The graph could not be built or failed validation. `problems` lists every reason."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


class Stage(StrEnum):
    T1 = "t1"
    """Intake and vitals: department suggestion for the nurse."""
    T2 = "t2"
    """Lab or image results: care suggestions for the doctor."""
    T3 = "t3"
    """New medication orders: medication issues for the pharmacist."""


REVIEWER: dict[Stage, StaffRole] = {Stage.T1: StaffRole.NURSE, Stage.T2: StaffRole.DOCTOR, Stage.T3: StaffRole.PHARMACIST}
TASK: dict[Stage, ReasoningTask | None] = {Stage.T1: ReasoningTask.DEPARTMENT, Stage.T2: ReasoningTask.CARE, Stage.T3: None}
CHECKPOINT_ID: dict[Stage, str] = {Stage.T1: "nurse_check", Stage.T2: "doctor_check", Stage.T3: "pharmacist_check"}

MAX_NODE_ID = 64
"""Longest node id the Compiler makes. Backend columns are 128 (node_runs.node_id, outputs.node_id),
and checkpoint ids are '{graph_id}:{node_id}' with graph ids of up to 128."""
MAX_OUTPUT_ID = 128
"""outputs.output_id in the backend."""
_MAX_OUTPUT_SUFFIX = 16
"""Room left after the output id prefix for '-department', '-findings', '-abstain' and the like."""


def stage_of(graph: CaseGraph) -> Stage:
    """The stage of a compiled graph, read from its Human Checkpoint's reviewer."""
    role = next(n.reviewer_role for n in graph.nodes if n.kind is NodeKind.HUMAN_CHECKPOINT)
    return next(stage for stage, r in REVIEWER.items() if r is role)


T1_TEXT_KINDS = frozenset({TextKind.INTAKE_CONVERSATION, TextKind.CHIEF_COMPLAINT})


def select_stage(item) -> Stage | None:
    """Which stage a newly saved data item starts, or None if it starts nothing.

    - intake text (Voice Agent conversation or chief complaint) or vitals -> T1;
    - a lab series or an image -> T2;
    - a new-order medication list -> T3. The backend calls this only for orders it accepted
      from a doctor; this function does not check who wrote the order;
    - a ConfirmedResult never starts a compile (DESIGN.md C4), and neither do other
      medication lists or other clinical text (notes, reports).
    """
    t = TypeName(item.data_type)
    if t is TypeName.CLINICAL_TEXT:
        return Stage.T1 if item.kind in T1_TEXT_KINDS else None
    if t is TypeName.VITALS:
        return Stage.T1
    if t in (TypeName.LAB_SERIES, TypeName.CXR_IMAGE, TypeName.CT_VOLUME, TypeName.MRI_VOLUME):
        return Stage.T2
    if t is TypeName.MEDICATION_LIST and item.list_kind is MedicationListKind.NEW_ORDER:
        return Stage.T3
    return None


# ---------------------------------------------------------------- Provider profile


def slot(kind: NodeKind, task: ReasoningTask | None = None) -> str:
    """Profile key for a node: the node kind, plus the task for Reasoning (e.g. 'reasoning.department')."""
    return f"{kind.value}.{task.value}" if task else kind.value


class ProviderProfile(Contract):
    """Which Provider each node gets. Swapping a Provider is a change to this data, not to code.

    `defaults` is what `compile_graph` uses. `approved` lists other Providers that Regenerate
    may switch a node to (Provider-swap experiments). Keys are `slot(kind, task)`.
    Human Checkpoints are not in the profile: their Provider is the reviewer role.
    """

    name: str
    defaults: dict[str, ProviderRef]
    approved: dict[str, list[ProviderRef]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _legal(self) -> ProviderProfile:
        known = _slot_kinds()
        problems = []
        for key, refs in [*((k, [v]) for k, v in self.defaults.items()), *self.approved.items()]:
            kind = known.get(key)
            if kind is None:
                problems.append(f"unknown slot {key!r}")
                continue
            for ref in refs:
                if ref.kind not in NODE_LIBRARY[kind].providers:
                    problems.append(f"{key}: provider {ref.kind} is not allowed for {kind}")
        if problems:
            raise ValueError("; ".join(problems))
        return self

    def provider(self, kind: NodeKind, task: ReasoningTask | None = None) -> ProviderRef:
        key = slot(kind, task)
        if key not in self.defaults:
            raise CompileError([f"profile {self.name!r} has no Provider for {key}"])
        return self.defaults[key]

    def allows(self, kind: NodeKind, task: ReasoningTask | None, ref: ProviderRef) -> bool:
        """True if `ref` is this slot's default or an approved alternative (same kind, name and version)."""
        try:
            return self.resolve(kind, task, ref) is not None
        except CompileError:
            return False

    def resolve(self, kind: NodeKind, task: ReasoningTask | None, ref: ProviderRef) -> ProviderRef | None:
        """The profile's own ProviderRef for a requested one, or None if the slot has no such Provider.

        Matches on kind and name, and on model_version when the request gives one. The profile's
        ref is used as is; a request whose params differ from it raises CompileError, so a caller
        cannot change temperature or the prompt version of an approved Provider.
        """
        key = slot(kind, task)
        candidates = [*([self.defaults[key]] if key in self.defaults else []), *self.approved.get(key, [])]
        found = [c for c in candidates if (c.kind, c.name) == (ref.kind, ref.name)
                 and (ref.model_version is None or c.model_version == ref.model_version)]
        distinct = {c.model_dump_json() for c in found}
        if not found:
            return None
        if len(distinct) > 1:
            raise CompileError([f"{key}: {ref.kind}/{ref.name} is ambiguous; give its model_version"])
        chosen = found[0]
        if ref.params and ref.params != chosen.params:
            raise CompileError([f"{key}: params for {ref.kind}/{ref.name} differ from the approved Provider's"])
        return chosen


def slot_kind(key: str) -> tuple[NodeKind, ReasoningTask | None]:
    """The node kind and task of a profile key (the inverse of `slot`). Raises CompileError if unknown."""
    kind = _slot_kinds().get(key)
    if kind is None:
        raise CompileError([f"unknown slot {key!r}"])
    _, _, task = key.partition(".")
    return kind, ReasoningTask(task) if task else None


def _slot_kinds() -> dict[str, NodeKind]:
    keys = {slot(k): k for k in NodeKind if k not in (NodeKind.REASONING, NodeKind.HUMAN_CHECKPOINT)}
    keys.update({slot(NodeKind.REASONING, t): NodeKind.REASONING for t in ReasoningTask})
    return keys


class GraphIdentity(Contract):
    """Server-owned identity of the graph being compiled. The Compiler never makes ids or reads the clock."""

    graph_id: str = Field(min_length=1)
    created_at: datetime


# ---------------------------------------------------------------- compile


def compile_graph(
    snapshot: Snapshot,
    stage: Stage,
    profile: ProviderProfile,
    identity: GraphIdentity,
    *,
    order_item_ids: list[str] | None = None,
) -> CaseGraph:
    """Build and validate one stage graph from the Snapshot. Raises CompileError.

    Item selection (DESIGN.md C4, design review):
    - intake text, vitals, labs and images come from the Snapshot's encounter only, so
      an earlier visit's labs are not read as current evidence;
    - T2 Reader: Text also reads this encounter's ConfirmedResults (the T1 decision);
    - T3 reads every active new-order list in this encounter and its latest HomeMedicationReview.
      Later medication lists and intake text remain evidence for review. Before staff review,
      it uses prior lists and this encounter's patient-reported lists.
      A replacement only takes effect in a Snapshot containing it.

    A Snapshot without an encounter (`encounter_id` None) reads only items that have no encounter
    either, so it never pulls in another visit's data or ConfirmedResults. Its graph also never
    uses the Output Store cache (the Executor neither looks up nor writes cache keys).
    """
    nodes = _select_nodes(snapshot, stage, profile, order_item_ids)
    graph = CaseGraph(
        graph_id=identity.graph_id,
        patient_id=snapshot.patient_id,
        encounter_id=snapshot.encounter_id,
        version=1,
        reason=GraphReason.NEW_DATA,
        assessment_time=snapshot.assessment_time,
        snapshot_hash=snapshot.content_hash(),
        created_at=identity.created_at,
        nodes=nodes,
        edges=wire(nodes),
    )
    _raise_if_invalid(graph, snapshot)
    return graph


def _select_nodes(
    snapshot: Snapshot, stage: Stage, profile: ProviderProfile, order_item_ids: list[str] | None
) -> list[GraphNode]:
    current = [i for i in snapshot.items if i.encounter_id == snapshot.encounter_id]  # None matches None only
    current_ids = {i.item_id for i in current}

    def ids(items) -> list[str]:
        return [i.item_id for i in sorted(items, key=lambda i: (i.available_at, i.item_id))]

    def of(t: TypeName, items=current) -> list:
        return [i for i in items if i.data_type == t]

    text = [i for i in of(TypeName.CLINICAL_TEXT) if isinstance(i, ClinicalText)]
    vitals = of(TypeName.VITALS)
    nodes: list[GraphNode] = []

    def add(node_id: str, kind: NodeKind, items: list[str], task: ReasoningTask | None = None) -> None:
        nodes.append(GraphNode(node_id=node_id, kind=kind, provider=profile.provider(kind, task),
                               input_item_ids=items, task=task))

    text_ids = ids(text)
    if stage is Stage.T2:
        text_ids += ids(of(TypeName.CONFIRMED_RESULT))
    if text_ids:
        add("read_text", NodeKind.READER_TEXT, text_ids)
    if stage in (Stage.T1, Stage.T2) and vitals:
        add("read_vitals", NodeKind.READER_VITALS_LABS, ids(vitals))
    if stage is Stage.T2:
        labs = of(TypeName.LAB_SERIES)
        if labs:
            add("read_labs", NodeKind.READER_VITALS_LABS, ids(labs))
        for t, kind, prefix in (
            (TypeName.CXR_IMAGE, NodeKind.READER_CXR, "read_cxr"),
            (TypeName.CT_VOLUME, NodeKind.READER_CT_MRI, "read_ct"),
            (TypeName.MRI_VOLUME, NodeKind.READER_CT_MRI, "read_mri"),
        ):
            for item_id in ids(of(t)):
                add(image_reader_id(prefix, item_id), kind, [item_id])

    # Red-flag reads raw vitals and the patient's own words (chief complaint, intake conversation) directly,
    # never a Reader's output, so a slow or failed model can't delay or hide an Alert.
    symptom_text = [i for i in text if i.kind in red_flag_symptoms.TEXT_KINDS]
    nodes.append(GraphNode(node_id="red_flag", kind=NodeKind.RED_FLAG,
                           provider=profile.provider(NodeKind.RED_FLAG), input_item_ids=ids([*vitals, *symptom_text])))

    if stage is Stage.T3:
        meds = [i for i in snapshot.items if isinstance(i, MedicationList)]
        orders = [i for i in meds if i.list_kind is MedicationListKind.NEW_ORDER and i.item_id in current_ids]
        if order_item_ids is not None:
            # Check the trigger, retaining unrelated active orders so duplicates across lists are found.
            unknown = set(order_item_ids) - {i.item_id for i in orders}
            if unknown:
                raise CompileError([f"order items are not new-order lists of this encounter: {sorted(unknown)}"])
        superseded = {order.supersedes_item_id for order in orders if order.supersedes_item_id is not None}
        orders = [order for order in orders if order.item_id not in superseded]
        if not orders:
            raise CompileError(["T3 needs at least one new-order medication list in the Snapshot"])
        prior = [i for i in meds if i.list_kind is MedicationListKind.PRIOR]
        reported = [i for i in meds if i.list_kind is MedicationListKind.PATIENT_REPORTED and i.item_id in current_ids]
        review = max(
            (i for i in current if isinstance(i, HomeMedicationReview)),
            key=lambda i: (i.available_at, i.item_id), default=None,
        )
        home = [review] if review is not None else prior + reported
        if review is not None:
            home += [
                i for i in (*prior, *reported, *text)
                if i.encounter_id == review.encounter_id and i.available_at >= review.available_at
            ]
        histories = [i for i in snapshot.items if isinstance(i, AllergyHistory)]
        selected = []
        if histories:
            def assessed(item: AllergyHistory):
                return item.event_time or item.available_at

            latest = max(map(assessed, histories))
            definitive = [i for i in histories if i.status is not AllergyStatus.UNKNOWN]
            last_definitive = max(map(assessed, definitive), default=None)
            selected = [i for i in histories if assessed(i) == latest or (
                i.status is not AllergyStatus.UNKNOWN and assessed(i) == last_definitive
            )]
        add("pharma", NodeKind.PHARMA_AGENT, ids(orders) + ids(home) + ids(selected))
    else:
        add("reasoning", NodeKind.REASONING, [], task=TASK[stage])

    role = REVIEWER[stage]
    nodes.append(GraphNode(node_id=CHECKPOINT_ID[stage], kind=NodeKind.HUMAN_CHECKPOINT,
                           provider=ProviderRef(kind=ProviderKind.HUMAN, name=role.value), reviewer_role=role))
    return nodes


def image_reader_id(prefix: str, item_id: str) -> str:
    """Stable node id for the Reader of one image, derived from its item id.

    Only [A-Za-z0-9_.-] are kept (checkpoint ids are '{graph_id}:{node_id}'); if anything
    had to be replaced, or the id would be longer than MAX_NODE_ID, the readable part is cut
    and a hash of the item id keeps two images apart.
    """
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", item_id)
    node_id = f"{prefix}_{safe}"
    if safe == item_id and len(node_id) <= MAX_NODE_ID:
        return node_id
    digest = _short_hash(item_id, 12)
    return f"{node_id[:MAX_NODE_ID - len(digest) - 1]}_{digest}"


def output_id_prefix(graph_id: str, node_id: str) -> str:
    """RunContext.id_prefix for a node run: 'o-{graph_id}-{node_id}', hash-shortened when needed so
    every output id ('{prefix}-{suffix}') fits MAX_OUTPUT_ID. Unique per (graph, node)."""
    prefix = f"o-{graph_id}-{node_id}"
    if len(prefix) <= MAX_OUTPUT_ID - _MAX_OUTPUT_SUFFIX:
        return prefix
    return f"o-{graph_id[:48]}-{node_id[:24]}-{_short_hash(graph_id + chr(0) + node_id, 16)}"


def _short_hash(text: str, n: int) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:n]


def wire(nodes: list[GraphNode]) -> list[Edge]:
    """Edges for a stage graph, by type (Figure 3.2, DESIGN.md C11).

    - every Reader -> Reasoning (every type it produces, so an illegal pairing such as ImageTokens
      to an external model shows up in check_graph) and, for Reader: Text, -> Pharma Agent
      (Findings with medications and allergies);
    - Red-flag reads only deterministic inputs: its raw Vitals items and Findings from Readers with
      a rules Provider. With none it still runs and raises a coverage Alert (check_graph allows a
      Red-flag with no input). Unlike Figure 3.2 and demo_t1_graph(), a stalled model Reader
      therefore never delays the Alerts;
    - Red-flag -> Reasoning (Alerts) and Red-flag -> the Human Checkpoint (Alerts), always direct;
    - Reasoning -> the Human Checkpoint: every output its task can make, Abstention included;
    - Pharma Agent -> the Human Checkpoint (MedicationIssues).
    """
    by_kind: dict[NodeKind, list[GraphNode]] = {}
    for n in nodes:
        by_kind.setdefault(n.kind, []).append(n)
    red_flags = by_kind.get(NodeKind.RED_FLAG, [])
    reasoning = by_kind.get(NodeKind.REASONING, [])
    pharma = by_kind.get(NodeKind.PHARMA_AGENT, [])
    checkpoints = by_kind.get(NodeKind.HUMAN_CHECKPOINT, [])
    edges: set[tuple[str, str, TypeName]] = set()

    readers = [n for n in nodes if NODE_LIBRARY[n.kind].is_reader]
    findings_readers = [r for r in readers if TypeName.FINDINGS in produces(r.kind, r.provider.kind, params=r.provider.params)]
    for r in readers:
        for t in produces(r.kind, r.provider.kind, params=r.provider.params):
            for rs in reasoning:
                edges.add((r.node_id, rs.node_id, t))
        if r.kind is NodeKind.READER_TEXT:
            for ph in pharma:
                edges.add((r.node_id, ph.node_id, TypeName.FINDINGS))
    for rf in red_flags:
        for r in (r for r in findings_readers if deterministic_source(r)):
            edges.add((r.node_id, rf.node_id, TypeName.FINDINGS))
    for rf in red_flags:
        for target in (*reasoning, *checkpoints):
            edges.add((rf.node_id, target.node_id, TypeName.ALERTS))
    for cp in checkpoints:
        for rs in reasoning:
            for t in produces(rs.kind, rs.provider.kind, rs.task):
                edges.add((rs.node_id, cp.node_id, t))
        for ph in pharma:
            edges.add((ph.node_id, cp.node_id, TypeName.MEDICATION_ISSUES))
    return [Edge(source=s, target=t, type=ty) for s, t, ty in sorted(edges)]


def deterministic_source(node: GraphNode) -> bool:
    """True if Red-flag may depend on this node: a rules Provider, never a model."""
    return node.provider.kind is ProviderKind.RULES


# ---------------------------------------------------------------- validation


def validate_graph(graph: CaseGraph, snapshot: Snapshot) -> list[str]:
    """check_graph() plus this package's own rules (empty list = valid).

    check_graph() already checks types, cycles, mandatory nodes, the Snapshot, allowed Providers,
    local_only data, that every node has input and leads to a checkpoint, Red-flag Alerts going
    straight to every checkpoint, and the reviewer for each result type. On top of that:
    - a stage graph has exactly one Human Checkpoint (DESIGN.md C11), so it is the only terminal node;
    - every model Provider is pinned to a `model_version`, so the CacheKey names the exact model
      (rules Providers carry their rule-set version; checkpoints name the reviewer);
    - node ids fit MAX_NODE_ID.
    """
    problems = check_graph(graph, snapshot)
    checkpoints = [n.node_id for n in graph.nodes if n.kind is NodeKind.HUMAN_CHECKPOINT]
    if len(checkpoints) != 1:
        problems.append(f"a stage graph has exactly one Human Checkpoint, found {len(checkpoints)}")
    for n in graph.nodes:
        if n.provider.kind not in (ProviderKind.RULES, ProviderKind.HUMAN) and not n.provider.model_version:
            problems.append(f"{n.node_id}: Provider {n.provider.kind}/{n.provider.name} has no model_version")
        if len(n.node_id) > MAX_NODE_ID:
            problems.append(f"{n.node_id[:MAX_NODE_ID]}...: node id longer than {MAX_NODE_ID}")
    return problems


def _raise_if_invalid(graph: CaseGraph, snapshot: Snapshot) -> None:
    problems = validate_graph(graph, snapshot)
    if problems:
        raise CompileError(problems)


# ---------------------------------------------------------------- Regenerate / Ablation


def compile_regeneration(
    parent: CaseGraph,
    snapshot: Snapshot,
    request: RegenerateRequest,
    profile: ProviderProfile,
    identity: GraphIdentity,
) -> CaseGraph:
    """Child graph for a RegenerateRequest (proposal 3.2.3). Raises CompileError.

    Uses the parent's exact Snapshot and stage. The parent's edges must be what `wire()` makes
    for its nodes, or it is not from a supported template. Surviving nodes keep their ids and
    items; `provider_overrides` swap Providers: each is resolved server-side to the profile's own
    ProviderRef for the slot (default or approved), and params that differ from it are rejected.
    `remove_node_ids` drop Readers only (Ablation). Edges are rebuilt with `wire()`, so a swapped
    image Reader that now makes Findings instead of ImageTokens is rewired. `removed_node_ids`
    lists only this version's removals; earlier ones are in the lineage (`parent_graph_id`).
    `version` is the depth from the root graph.
    """
    problems: list[str] = []
    by_id = {n.node_id: n for n in parent.nodes}
    def edge_set(edges: list[Edge]) -> set[tuple[str, str, TypeName]]:
        return {(e.source, e.target, e.type) for e in edges}

    if edge_set(parent.edges) != edge_set(wire(parent.nodes)):
        reason = "its edges differ from what wire() makes for its nodes"
        raise CompileError([f"parent {parent.graph_id} is not from a supported template ({reason})"])
    resolved: dict[str, ProviderRef] = {}
    for nid in [*request.provider_overrides, *request.remove_node_ids]:
        if nid not in by_id:
            problems.append(f"{nid}: not a node of {parent.graph_id}")
    for nid in request.remove_node_ids:
        if nid in by_id and not NODE_LIBRARY[by_id[nid].kind].is_reader:
            problems.append(f"{nid}: only Reader nodes can be removed ({by_id[nid].kind} is not a Reader)")
    for nid, ref in request.provider_overrides.items():
        node = by_id.get(nid)
        if node is None:
            continue
        if node.kind is NodeKind.HUMAN_CHECKPOINT:
            problems.append(f"{nid}: a Human Checkpoint's Provider is its reviewer and cannot be swapped")
            continue
        try:
            approved = profile.resolve(node.kind, node.task, ref)
        except CompileError as e:
            problems += [f"{nid}: {p}" for p in e.problems]
            continue
        if approved is None:
            problems.append(f"{nid}: Provider {ref.kind}/{ref.name} is not approved for {slot(node.kind, node.task)}")
        else:
            resolved[nid] = approved
    if problems:
        raise CompileError(problems)

    removed = set(request.remove_node_ids)
    nodes = [
        n.model_copy(update={"provider": resolved[n.node_id]}) if n.node_id in resolved else n
        for n in parent.nodes if n.node_id not in removed
    ]
    edges = wire(nodes)

    graph = CaseGraph(
        graph_id=identity.graph_id,
        patient_id=parent.patient_id,
        encounter_id=parent.encounter_id,
        version=parent.version + 1,
        parent_graph_id=parent.graph_id,
        reason=GraphReason.ABLATION if request.remove_node_ids else GraphReason.REGENERATE,
        assessment_time=parent.assessment_time,
        snapshot_hash=parent.snapshot_hash,
        created_at=identity.created_at,
        nodes=nodes,
        edges=edges,
        removed_node_ids=list(request.remove_node_ids),
    )
    _raise_if_invalid(graph, snapshot)
    return graph
