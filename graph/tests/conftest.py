"""Shared test helpers: synthetic items, a fake ModelPort and a one-call graph setup. No network, no DB."""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import timedelta

import pytest
from medx_contracts import examples as ex
from medx_contracts.common import FileRef, ImageFormat, Source, SourceKind
from medx_contracts.data import CXRImage, LabResult, LabSeries, Vitals
from medx_contracts.graph import ProviderRef
from medx_contracts.model_io import (
    AbstainResponse,
    CareResponse,
    DepartmentResponse,
    ReaderResponse,
    RunContext,
    to_outputs,
)
from medx_contracts.nodes import NodeKind, ProviderKind, ReasoningTask
from medx_contracts.outputs import Finding
from medx_contracts.snapshot import Snapshot, build_snapshot

from medx_graph import (
    GraphIdentity,
    InMemoryRunStore,
    ModelResult,
    NodeFailure,
    ProviderProfile,
    Stage,
    compile_graph,
    demo_profile,
)
from medx_graph.compiler import slot

SYN = Source(kind=SourceKind.SYNTHETIC)
EXT_TEXT = ProviderRef(kind=ProviderKind.EXTERNAL_MODEL, name="external:gpt", model_version="2026-10",
                       params={"prompt_version": "gw-2"}, deterministic=False)
EXT_VISION = ProviderRef(kind=ProviderKind.EXTERNAL_MODEL, name="external:vision", model_version="2026-10",
                         params={"prompt_version": "gw-2"}, deterministic=False)


def profile_with(**changes: ProviderRef) -> ProviderProfile:
    """demo_profile() with some defaults replaced, keys like reader_cxr or reasoning__care."""
    p = demo_profile()
    defaults = dict(p.defaults)
    for key, ref in changes.items():
        defaults[key.replace("__", ".")] = ref
    return ProviderProfile(name="test", defaults=defaults, approved={
        slot(NodeKind.REASONING, ReasoningTask.DEPARTMENT): [EXT_TEXT],
        slot(NodeKind.REASONING, ReasoningTask.CARE): [EXT_TEXT],
        slot(NodeKind.READER_TEXT): [EXT_TEXT],
        slot(NodeKind.READER_CXR): [EXT_VISION],
    })


def items_t1() -> list:
    """The example patient's items without the T2/T3 ones."""
    return [i for i in ex.demo_items() if i.item_id in ("it-home-meds", "it-intake", "it-vitals")]


def snap(items: list, at=ex.T1_TIME) -> Snapshot:
    return build_snapshot(items, ex.PATIENT, at, ex.ENCOUNTER)


def vitals(item_id="it-v2", minutes=5, **values) -> Vitals:
    return Vitals(item_id=item_id, patient_id=ex.PATIENT, encounter_id=ex.ENCOUNTER, available_at=ex.T0 + timedelta(
        minutes=minutes), source=SYN, **(values or {"heart_rate": 80}))


def lab(item_id="it-lab2", minutes=60, **kw) -> LabSeries:
    at = ex.T0 + timedelta(minutes=minutes)
    result = LabResult(name="Creatinine", value=kw.get("value", 1.0), unit="mg/dL", ref_low=0.6, ref_high=1.2,
                       reported_at=at)
    return LabSeries(item_id=item_id, patient_id=ex.PATIENT, encounter_id=ex.ENCOUNTER, available_at=at, source=SYN,
                     results=[result])


def cxr(item_id: str, minutes=70) -> CXRImage:
    return CXRImage(item_id=item_id, patient_id=ex.PATIENT, encounter_id=ex.ENCOUNTER,
                    available_at=ex.T0 + timedelta(minutes=minutes), source=SYN,
                    file=FileRef(uri=f"s3://test/{item_id}.png", sha256="1" * 64), format=ImageFormat.PNG)


def identity(graph_id="g1", at=ex.T1_TIME) -> GraphIdentity:
    return GraphIdentity(graph_id=graph_id, created_at=at)


def setup_graph(store: InMemoryRunStore, snapshot: Snapshot, stage=Stage.T1, profile=None, graph_id="g1"):
    graph = compile_graph(snapshot, stage, profile or demo_profile(), identity(graph_id, snapshot.assessment_time))
    store.add_graph(graph, snapshot)
    return graph


def _ids(inputs: list) -> list[str]:
    return [getattr(x, "item_id", None) or x.output_id for x in inputs]


class FakeModel:
    """A ModelPort with scripted behaviour per node_id. Each call takes the next scripted action:
    "ok" (default), "abstain", "hang", an asyncio.Event to wait on, or a NodeFailure to return.
    It appends its call id to `call_id_sink` when the call starts, like the Gateway, and records
    the `max_calls` budget of every call in `budgets`."""

    def __init__(self, script: dict[str, list] | None = None, delay: float = 0.0) -> None:
        self.script = {k: list(v) for k, v in (script or {}).items()}
        self.delay = delay
        self.calls: list[str] = []
        self.started: dict[str, asyncio.Event] = {}
        self.in_flight: Counter = Counter()
        self.peak: Counter = Counter()
        self.budgets: list[tuple[str, int]] = []

    def count(self, node_id: str) -> int:
        return self.calls.count(node_id)

    async def run_node(self, provider: ProviderRef, ctx: RunContext, inputs: list, *, max_calls: int = 2,
                       call_id_sink: list[str] | None = None) -> ModelResult:
        self.calls.append(ctx.node_id)
        self.budgets.append((ctx.node_id, max_calls))
        n = len(self.calls)
        if call_id_sink is not None:
            call_id_sink.append(f"call-{n}")
        self.started.setdefault(ctx.node_id, asyncio.Event()).set()
        for key in ("all", provider.name):
            self.in_flight[key] += 1
            self.peak[key] = max(self.peak[key], self.in_flight[key])
        try:
            queue = self.script.get(ctx.node_id, [])
            action = queue.pop(0) if queue else "ok"
            if isinstance(action, NodeFailure):
                return ModelResult(problem=action, call_ids=[f"call-{n}"])
            if action == "hang":
                await asyncio.sleep(3600)
            if isinstance(action, asyncio.Event):
                await action.wait()
            await asyncio.sleep(self.delay)
            response = AbstainResponse(reason="unclear", missing_data=["x"]) if action == "abstain" else _reply(ctx, inputs)
            outputs, problems = to_outputs(response, ctx, inputs)
            assert not problems, problems
            return ModelResult(outputs=outputs, abstained=action == "abstain", call_ids=[f"call-{n}"])
        finally:
            for key in ("all", provider.name):
                self.in_flight[key] -= 1


def _reply(ctx: RunContext, inputs: list):
    cites = _ids(inputs)
    if ctx.kind is NodeKind.REASONING:
        if ctx.task is ReasoningTask.DEPARTMENT:
            return DepartmentResponse(cites=cites, summary="Synthetic summary.", department="internal_medicine",
                                      rationale="Synthetic rationale.")
        return CareResponse(cites=cites, summary="Synthetic summary.", rationale="Synthetic rationale.")
    return ReaderResponse(cites=cites, summary="Synthetic reading.",
                          findings=[Finding(label="dyspnea", evidence=cites[:1])])


@pytest.fixture
def store() -> InMemoryRunStore:
    return InMemoryRunStore()

