"""The Case Graph arm: compile each stage graph from the patient's Snapshot and run it with the Executor.

Per patient: one in-memory Output Store, T1 (department, Red-flag, Abstention) if the case labels it and
T3 (Pharma Agent) if the case labels it. T2 has no gold label in Table 3.14, so it is not run. After both
stages, Replay: the same graphs are compiled again under new ids in the same store and executed with a
Provider port that fails if it is ever called. A graph whose nodes all succeeded must then reuse every
stored output: zero model calls, and the outputs equal the originals.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from medx_contracts.graph import CaseGraph, GraphStatus, NodeStatus, ProviderRef
from medx_contracts.model_io import RunContext
from medx_contracts.nodes import NodeKind
from medx_contracts.outputs import Abstention, Alerts, DepartmentSuggestion, MedicationIssues
from medx_graph import (
    CompileError,
    ExecutorConfig,
    FailureKind,
    GraphIdentity,
    InMemoryRunStore,
    ModelPort,
    ModelResult,
    NodeFailure,
    ProviderProfile,
    Stage,
    compile_graph,
    default_registry,
    execute,
)

from .cases import EvalCase, normalise_label
from .outcome import PatientOutcome, issue_types, red_flag_ids

OK = {NodeStatus.DONE, NodeStatus.CACHED, NodeStatus.WAITING_CONFIRMATION}
BOOKKEEPING = {"output_id", "graph_id", "produced_at"}
"""Fields that legitimately differ between a graph and its Replay (new graph id, new ids, new time)."""


class CountingPort:
    """A ModelPort that counts the calls it passes on."""

    def __init__(self, port: ModelPort) -> None:
        self.port, self.invocations = port, 0

    async def run_node(self, provider: ProviderRef, ctx: RunContext, inputs: list, *, max_calls: int = 2,
                       call_id_sink: list[str] | None = None) -> ModelResult:
        self.invocations += 1
        return await self.port.run_node(provider, ctx, inputs, max_calls=max_calls, call_id_sink=call_id_sink)


class ReplayPort:
    """The port a Replay runs with. Any call is a failure of Replay, and it is counted."""

    def __init__(self) -> None:
        self.invocations = 0

    async def run_node(self, provider: ProviderRef, ctx: RunContext, inputs: list, *, max_calls: int = 2,
                       call_id_sink: list[str] | None = None) -> ModelResult:
        self.invocations += 1
        return ModelResult(problem=NodeFailure(FailureKind.UNSUPPORTED, "Replay must not call a model"))


@dataclass
class _Stage:
    stage: Stage
    graph: CaseGraph
    status: GraphStatus | None


def _content(store: InMemoryRunStore, graph: CaseGraph) -> dict[str, list[dict[str, Any]]]:
    return {n.node_id: [o.model_dump(mode="json", exclude=BOOKKEEPING) for o in store.outputs_of(graph.graph_id, n.node_id)]
            for n in graph.nodes}


class GraphArm:
    mode = "graph"

    def __init__(self, name: str, provider_name: str, profile: ProviderProfile, port: ModelPort, *,
                 config: ExecutorConfig | None = None, replay: bool = True,
                 registry_kwargs: dict[str, Any] | None = None) -> None:
        """`registry_kwargs` go to `default_registry()` (catalogue, fest, ddinter): without them the Pharma Agent
        uses its bundled synthetic dictionary."""
        self.name, self.provider, self.profile, self.port = name, provider_name, profile, port
        self.revision = profile.provider(NodeKind.READER_TEXT).model_version or ""
        self.config = config or ExecutorConfig()
        self.replay = replay
        self.registry_kwargs = registry_kwargs or {}

    async def run(self, case: EvalCase) -> PatientOutcome:
        out = PatientOutcome(case.patient_id)
        snapshot = case.snapshot()
        store = InMemoryRunStore()
        port = CountingPort(self.port)
        registry = default_registry(port, **self.registry_kwargs)
        ran: list[_Stage] = []
        started = time.perf_counter()
        wanted = []
        if case.gold.t1_labelled or case.gold.red_flags is not None:
            wanted.append(Stage.T1)
        if case.gold.medication_issues is not None:
            wanted.append(Stage.T3)
        for stage in wanted:
            gid = f"eval-{case.patient_id}-{stage.value}"
            try:
                graph = compile_graph(snapshot, stage, self.profile,
                                      GraphIdentity(graph_id=gid, created_at=snapshot.assessment_time))
            except CompileError as e:
                out.failures.append(f"{stage.value}: compile error: {e.problems[0][:120]}")
                continue
            store.add_graph(graph, snapshot)
            status = await execute(gid, store, registry, config=self.config)
            ran.append(_Stage(stage, graph, status))
        out.wall_s = time.perf_counter() - started

        for r in ran:
            self._read(out, store, r)
        for r in ran:
            out.model_calls += sum(len(store.run(r.graph.graph_id, n.node_id).gateway_call_ids) for n in r.graph.nodes)
        if Stage.T1 in wanted and not any(r.stage is Stage.T1 for r in ran):
            out.t1_failed = True
        if Stage.T3 in wanted and not any(r.stage is Stage.T3 for r in ran):
            out.t3_failed = True
        if self.replay:
            out.replay = await self._replay(case, snapshot, store, ran)
        return out

    def _read(self, out: PatientOutcome, store: InMemoryRunStore, r: _Stage) -> None:
        gid = r.graph.graph_id
        for n in r.graph.nodes:
            run = store.run(gid, n.node_id)
            if run.status in (NodeStatus.FAILED, NodeStatus.SKIPPED):
                out.failures.append(f"{r.stage.value}:{n.node_id}: {(run.error or run.status)[:100]}")
        if r.stage is Stage.T1:
            reasoning = store.outputs_of(gid, "reasoning")
            suggestion = next((o for o in reasoning if isinstance(o, DepartmentSuggestion)), None)
            out.abstained = any(isinstance(o, Abstention) for o in reasoning)
            out.department = normalise_label(suggestion.department) if suggestion else None
            out.t1_failed = suggestion is None and not out.abstained
            out.red_flags = red_flag_ids(next((o for o in store.outputs_of(gid, "red_flag") if isinstance(o, Alerts)), None))
        else:
            issues = next((o for o in store.outputs_of(gid, "pharma") if isinstance(o, MedicationIssues)), None)
            out.issues = issue_types(issues)
            out.t3_failed = issues is None

    async def _replay(self, case: EvalCase, snapshot, store: InMemoryRunStore, ran: list[_Stage]) -> dict[str, int]:
        """Replay every graph that finished with all nodes successful. Failed or partial runs are never cached
        (by design), so they are Regenerate, not Replay, and are left out."""
        port = ReplayPort()
        registry = default_registry(port, **self.registry_kwargs)
        graphs = zero = exact = 0
        for r in ran:
            if r.status is not GraphStatus.WAITING_CONFIRMATION or any(
                    store.run(r.graph.graph_id, n.node_id).status not in OK for n in r.graph.nodes):
                continue
            gid = f"{r.graph.graph_id}-replay"
            replayed = compile_graph(snapshot, r.stage, self.profile,
                                     GraphIdentity(graph_id=gid, created_at=snapshot.assessment_time))
            store.add_graph(replayed, snapshot)
            before = port.invocations
            status = await execute(gid, store, registry, config=ExecutorConfig(use_cache=True))
            graphs += 1
            made_calls = port.invocations > before or any(
                store.run(gid, n.node_id).gateway_call_ids for n in replayed.nodes)
            zero += not made_calls
            exact += (status is r.status and _content(store, replayed) == _content(store, r.graph))
        return {"graphs": graphs, "zero_calls": zero, "exact": exact}
