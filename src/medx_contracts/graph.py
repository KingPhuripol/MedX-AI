"""Case Graph structure, Cache Key and per-node run records.

`check_graph` implements the four validation rules of proposal 3.2.2 step 5 at the
contract level so every component checks graphs the same way. The Compiler (R65)
is still responsible for building graphs; this only says whether one is valid.
"""

from __future__ import annotations

from collections import defaultdict, deque
from enum import StrEnum
from typing import Any

from pydantic import Field, JsonValue, model_validator

from .common import Contract, DataPolicy, StaffRole, Timestamp, TypeName, stable_hash
from .nodes import MANDATORY_NODES, NODE_LIBRARY, NodeKind, ProviderKind, ReasoningTask, accepts, produces
from .snapshot import Snapshot


class ProviderRef(Contract):
    kind: ProviderKind
    name: str = Field(examples=["medgemma-27b-lora-pilot", "external:gpt", "rules:redflag", "nurse"])
    model_version: str | None = None
    params: dict[str, JsonValue] = Field(default_factory=dict, description="e.g. temperature, max_tokens, prompt id.")
    deterministic: bool = Field(
        default=True,
        description="Greedy decoding / rules. External Providers may differ on rerun and should set False.",
    )


class GraphNode(Contract):
    node_id: str = Field(min_length=1)
    kind: NodeKind
    provider: ProviderRef
    input_item_ids: list[str] = Field(
        default_factory=list, description="Snapshot items fed directly to this node."
    )
    task: ReasoningTask | None = Field(default=None, description="Reasoning nodes only.")
    reviewer_role: StaffRole | None = Field(default=None, description="Human Checkpoints only.")

    @model_validator(mode="after")
    def _kind_specific(self) -> GraphNode:
        if self.kind is NodeKind.REASONING and self.task is None:
            raise ValueError("reasoning node needs a task")
        if self.kind is not NodeKind.REASONING and self.task is not None:
            raise ValueError("only reasoning nodes have a task")
        if self.kind is NodeKind.HUMAN_CHECKPOINT and self.reviewer_role is None:
            raise ValueError("human checkpoint needs a reviewer_role")
        if self.kind is not NodeKind.HUMAN_CHECKPOINT and self.reviewer_role is not None:
            raise ValueError("only human checkpoints have a reviewer_role")
        return self


class Edge(Contract):
    source: str = Field(description="node_id producing the value")
    target: str = Field(description="node_id consuming the value")
    type: TypeName


class GraphReason(StrEnum):
    NEW_DATA = "new_data"
    REGENERATE = "regenerate"
    ABLATION = "ablation"


class CaseGraph(Contract):
    """One compiled graph version for one patient at one assessment time. Never edited after creation."""

    graph_id: str = Field(min_length=1)
    patient_id: str
    encounter_id: str | None = None
    version: int = Field(ge=1)
    parent_graph_id: str | None = None
    reason: GraphReason = GraphReason.NEW_DATA
    assessment_time: Timestamp
    snapshot_hash: str
    created_at: Timestamp
    nodes: list[GraphNode]
    edges: list[Edge] = Field(default_factory=list)
    removed_node_ids: list[str] = Field(
        default_factory=list,
        description=(
            "Ablation graphs: parent-graph Reader node_ids removed in this version. "
            "The Backend checks against the parent that each one was a Reader."
        ),
    )

    @model_validator(mode="after")
    def _ids(self) -> CaseGraph:
        ids = [n.node_id for n in self.nodes]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate node_id")
        known = set(ids)
        for e in self.edges:
            if e.source not in known or e.target not in known:
                raise ValueError(f"edge {e.source}->{e.target} references an unknown node")
        still_there = known & set(self.removed_node_ids)
        if still_there:
            raise ValueError(f"removed nodes are still in the graph: {sorted(still_there)}")
        if self.reason in (GraphReason.REGENERATE, GraphReason.ABLATION) and self.parent_graph_id is None:
            raise ValueError(f"a {self.reason} graph needs parent_graph_id")
        if self.reason is GraphReason.ABLATION and not self.removed_node_ids:
            raise ValueError("an ablation graph must list removed_node_ids")
        if self.reason is not GraphReason.ABLATION and self.removed_node_ids:
            raise ValueError("removed_node_ids is only for ablation graphs")
        return self

    def node(self, node_id: str) -> GraphNode:
        return next(n for n in self.nodes if n.node_id == node_id)


def topological_order(graph: CaseGraph) -> list[str] | None:
    """Node ids in dependency order, or None if the graph has a cycle."""
    indeg: dict[str, int] = {n.node_id: 0 for n in graph.nodes}
    out: dict[str, list[str]] = defaultdict(list)
    for e in graph.edges:
        out[e.source].append(e.target)
        indeg[e.target] += 1
    queue = deque(sorted(n for n, d in indeg.items() if d == 0))
    order: list[str] = []
    while queue:
        n = queue.popleft()
        order.append(n)
        for m in sorted(out[n]):
            indeg[m] -= 1
            if indeg[m] == 0:
                queue.append(m)
    return order if len(order) == len(indeg) else None


def check_graph(graph: CaseGraph, snapshot: Snapshot) -> list[str]:
    """Return every rule violation (empty list = valid). Proposal 3.2.2 step 5:

    1. types between connected nodes match
    2. the graph has no cycles
    3. all mandatory nodes are present
    4. every data item comes from the same Snapshot
    plus wiring rules so that "present" also means "connected":
    - each node's Provider is allowed for its kind
    - every node has input (items or incoming edges) and leads to a Human Checkpoint
    - every Red-flag node sends Alerts straight to EVERY Human Checkpoint (the model cannot
      hide them, and the pharmacist sees them too: DESIGN.md C11)
    - department suggestions go to a nurse, care suggestions to a doctor, medication issues
      to a pharmacist
    - no external-model node can receive local_only data, directly or from upstream nodes
      (compile-time half of R72; the Gateway still checks every call at run time)
    - every Reasoning node routes its main result (department / care suggestion), CaseSummary
      and Abstention to a Human Checkpoint, so staff see the result whether it succeeds or abstains
    """
    problems: list[str] = []
    items_by_id = {i.item_id: i for i in snapshot.items}

    if graph.patient_id != snapshot.patient_id:
        problems.append("graph and snapshot are for different patients")
    if graph.encounter_id != snapshot.encounter_id:
        problems.append("graph and snapshot are for different encounters")
    if graph.assessment_time != snapshot.assessment_time:
        problems.append("graph assessment_time differs from snapshot")
    if graph.snapshot_hash != snapshot.content_hash():
        problems.append("snapshot_hash does not match the snapshot")

    for node in graph.nodes:
        spec = NODE_LIBRARY[node.kind]
        if node.provider.kind not in spec.providers:
            problems.append(f"{node.node_id}: provider {node.provider.kind} not allowed for {node.kind}")
        node_accepts = accepts(node.kind, node.provider.kind)
        for item_id in node.input_item_ids:
            item = items_by_id.get(item_id)
            if item is None:
                problems.append(f"{node.node_id}: item {item_id} is not in the snapshot")
            elif TypeName(item.data_type) not in node_accepts:
                problems.append(f"{node.node_id}: cannot take {item.data_type} item {item_id}")

    by_id = {n.node_id: n for n in graph.nodes}
    incoming: dict[str, list[Edge]] = defaultdict(list)
    outgoing: dict[str, list[Edge]] = defaultdict(list)
    for e in graph.edges:
        src, dst = by_id[e.source], by_id[e.target]
        incoming[e.target].append(e)
        outgoing[e.source].append(e)
        if e.type not in produces(src.kind, src.provider.kind, src.task, params=src.provider.params):
            problems.append(f"edge {e.source}->{e.target}: {src.kind}/{src.provider.kind} does not produce {e.type}")
        if e.type not in accepts(dst.kind, dst.provider.kind):
            problems.append(f"edge {e.source}->{e.target}: {dst.kind}/{dst.provider.kind} does not accept {e.type}")

    if topological_order(graph) is None:
        problems.append("graph has a cycle")

    present = {n.kind for n in graph.nodes}
    for kind in sorted(MANDATORY_NODES - present):
        problems.append(f"mandatory node missing: {kind}")
    checkpoints = {n.node_id for n in graph.nodes if n.kind is NodeKind.HUMAN_CHECKPOINT}
    reaches_staff = _nodes_reaching(checkpoints, incoming)
    for node in graph.nodes:
        nid = node.node_id
        # Red-flag is mandatory and always runs: with no input it raises a coverage Alert (no vitals),
        # so a graph whose data has no vitals (e.g. T3 on a new order alone) is still valid.
        if not node.input_item_ids and not incoming[nid] and node.kind is not NodeKind.RED_FLAG:
            problems.append(f"{nid}: has no input")
        if node.kind is not NodeKind.HUMAN_CHECKPOINT and nid not in reaches_staff:
            problems.append(f"{nid}: does not lead to any human checkpoint")
        if node.kind is NodeKind.RED_FLAG:
            alerted = {e.target for e in outgoing[nid] if e.type is TypeName.ALERTS}
            for cp in sorted(checkpoints - alerted):
                problems.append(f"{nid}: Alerts must go directly to every human checkpoint (missing {cp})")
        if node.kind is NodeKind.HUMAN_CHECKPOINT:
            for e in incoming[nid]:
                role = REVIEWER_FOR.get(e.type)
                if role is not None and node.reviewer_role is not role:
                    problems.append(f"{e.source}->{nid}: {e.type} is reviewed by the {role}, not the {node.reviewer_role}")
        if node.kind is NodeKind.REASONING:
            to_staff = {e.type for e in outgoing[nid] if e.target in checkpoints}
            main = TASK_MAIN_OUTPUT[node.task]
            if main not in to_staff:
                problems.append(f"{nid}: {main} must be routed to a human checkpoint")
            if TypeName.CASE_SUMMARY not in to_staff:
                problems.append(f"{nid}: CaseSummary must be routed to a human checkpoint")
            if TypeName.ABSTENTION not in to_staff:
                problems.append(f"{nid}: Abstention must be routed to a human checkpoint")

    order = topological_order(graph)
    if order is not None:
        local: set[str] = set()
        for nid in order:
            node = by_id[nid]
            from_items = any(
                items_by_id[i].data_policy is DataPolicy.LOCAL_ONLY for i in node.input_item_ids if i in items_by_id
            )
            if from_items or any(e.source in local for e in incoming[nid]):
                local.add(nid)
                if node.provider.kind is ProviderKind.EXTERNAL_MODEL:
                    problems.append(f"{nid}: external provider would receive local_only data")

    return problems


REVIEWER_FOR: dict[TypeName, StaffRole] = {
    TypeName.DEPARTMENT_SUGGESTION: StaffRole.NURSE,
    TypeName.CARE_SUGGESTION: StaffRole.DOCTOR,
    TypeName.MEDICATION_ISSUES: StaffRole.PHARMACIST,
}
"""Front Door workflow (proposal 3.5): who confirms each kind of result."""

TASK_MAIN_OUTPUT: dict[ReasoningTask, TypeName] = {
    ReasoningTask.DEPARTMENT: TypeName.DEPARTMENT_SUGGESTION,
    ReasoningTask.CARE: TypeName.CARE_SUGGESTION,
}


def _nodes_reaching(targets: set[str], incoming: dict[str, list[Edge]]) -> set[str]:
    """All nodes with a directed path to any of `targets` (targets included)."""
    seen = set(targets)
    stack = list(targets)
    while stack:
        for e in incoming[stack.pop()]:
            if e.source not in seen:
                seen.add(e.source)
                stack.append(e.source)
    return seen


class CacheKey(Contract):
    """Output Store key (proposal 3.2.3): node type, Provider, model version, parameters, input hash.

    Also includes the Reasoning task, so a department result is never reused as a care result.
    Anything else that changes the output (prompt/template version, rule-set version,
    preprocessing version) must be put in ProviderRef.params so it lands in the key.
    Human Checkpoints are never cached: a staff decision is not reusable output.
    """

    node_kind: NodeKind
    task: ReasoningTask | None
    provider_kind: ProviderKind
    provider_name: str
    model_version: str | None
    params: dict[str, JsonValue]
    input_hash: str

    @classmethod
    def for_node(cls, node: GraphNode, input_hash: str) -> CacheKey:
        if node.kind is NodeKind.HUMAN_CHECKPOINT:
            raise ValueError("human checkpoints are not cached")
        return cls(
            node_kind=node.kind,
            task=node.task,
            provider_kind=node.provider.kind,
            provider_name=node.provider.name,
            model_version=node.provider.model_version,
            params=node.provider.params,
            input_hash=input_hash,
        )

    def digest(self) -> str:
        return stable_hash(self)


def input_hash(payloads: list[Any]) -> str:
    """Hash of a node's inputs (items and upstream outputs as JSON-able dicts), order-independent."""
    return stable_hash(sorted(stable_hash(p) for p in payloads))


class NodeStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    CACHED = "cached"
    """Output read from the Output Store because the Cache Key was unchanged."""
    WAITING_CONFIRMATION = "waiting_confirmation"
    FAILED = "failed"
    SKIPPED = "skipped"


class GraphStatus(StrEnum):
    COMPILED = "compiled"
    RUNNING = "running"
    WAITING_CONFIRMATION = "waiting_confirmation"
    COMPLETED = "completed"
    FAILED = "failed"


class NodeRun(Contract):
    graph_id: str
    node_id: str
    status: NodeStatus
    cache_key: str | None = Field(default=None, description="CacheKey.digest()")
    output_ids: list[str] = Field(default_factory=list)
    gateway_call_ids: list[str] = Field(default_factory=list, description="Model Gateway log entries.")
    started_at: Timestamp | None = None
    finished_at: Timestamp | None = None
    error: str | None = None
