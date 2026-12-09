"""Reader: CXR with a self-hosted own model that takes images (MedGemma 2 E4B): the Compiler plans Findings,
the handler keeps every image check, and an own model without image input stays on the deferred Encoder path.
Synthetic data only; no network."""

from __future__ import annotations

import asyncio

from conftest import EXT_TEXT, cxr, identity, items_t1, profile_with, setup_graph, snap
from medx_contracts import examples as ex
from medx_contracts.common import DataPolicy, TypeName
from medx_contracts.graph import GraphNode, GraphStatus, NodeStatus, check_graph
from medx_contracts.model_io import RunContext
from medx_contracts.nodes import NodeKind, produces
from medx_contracts.outputs import Findings
from test_handlers_t2_t3 import AT, SpecialistModel, all_outputs, run

from medx_graph import FailureKind, ModelResult, NodeFailure, Stage, compile_graph, demo_profile, t2_registry
from medx_graph.nodes.image import OWN_IMAGE_DEFERRED, OwnCXRReaderHandler
from medx_graph.profiles import MEDGEMMA_E4B, OWN_DEV, medgemma_profile

CXR_NODE = "read_cxr_it-cxr"


def edges(graph) -> set[tuple[str, str, TypeName]]:
    return {(e.source, e.target, e.type) for e in graph.edges}


def test_produces_findings_only_for_an_own_model_that_takes_images():
    own, cxr_kind = OWN_DEV.kind, NodeKind.READER_CXR
    assert produces(cxr_kind, own) == frozenset({TypeName.IMAGE_TOKENS})
    assert produces(cxr_kind, own, params=OWN_DEV.params) == frozenset({TypeName.IMAGE_TOKENS})
    assert produces(cxr_kind, own, params=MEDGEMMA_E4B.params) == frozenset({TypeName.FINDINGS})
    assert produces(cxr_kind, own, params={"image_input": "yes"}) == frozenset({TypeName.IMAGE_TOKENS})
    assert produces(NodeKind.READER_CT_MRI, own, params=MEDGEMMA_E4B.params) == frozenset({TypeName.IMAGE_TOKENS})


def test_compiler_chooses_findings_for_an_image_capable_own_model_and_image_tokens_otherwise():
    _, snapshot = ex.demo_t2_graph()
    capable = compile_graph(snapshot, Stage.T2, medgemma_profile(), identity("g-med", ex.T2_TIME))
    plain = compile_graph(snapshot, Stage.T2, profile_with(reader_cxr=OWN_DEV), identity("g-own", ex.T2_TIME))

    assert {n.node_id: n.provider for n in capable.nodes}[CXR_NODE] == MEDGEMMA_E4B
    assert (CXR_NODE, "reasoning", TypeName.FINDINGS) in edges(capable)
    assert (CXR_NODE, "reasoning", TypeName.IMAGE_TOKENS) not in edges(capable)
    assert (CXR_NODE, "red_flag", TypeName.FINDINGS) not in edges(capable)  # a model: never into Red-flag
    assert (CXR_NODE, "reasoning", TypeName.IMAGE_TOKENS) in edges(plain)
    assert (CXR_NODE, "reasoning", TypeName.FINDINGS) not in edges(plain)
    assert check_graph(capable, snapshot) == []
    assert check_graph(plain, snapshot) == []


def test_findings_from_an_own_reader_may_reach_an_external_reasoning_node():
    """ImageTokens can't go to an external Provider; Findings can (here the CXR is synthetic)."""
    _, snapshot = ex.demo_t2_graph()
    profile = profile_with(reasoning__care=EXT_TEXT, reader_cxr=MEDGEMMA_E4B)
    graph = compile_graph(snapshot, Stage.T2, profile, identity("g-ext", ex.T2_TIME))
    assert (CXR_NODE, "reasoning", TypeName.FINDINGS) in edges(graph)


def test_medgemma_profile_leaves_the_default_profile_alone():
    med, demo = medgemma_profile(), demo_profile()
    for key in ("reader_text", "reader_cxr", "reasoning.department", "reasoning.care"):
        assert med.defaults[key] == MEDGEMMA_E4B and demo.defaults[key] != MEDGEMMA_E4B
    for key in ("red_flag", "reader_vitals_labs", "pharma_agent"):
        assert med.defaults[key] == demo.defaults[key]  # rules stay rules


def test_t2_runs_end_to_end_through_the_image_capable_own_model(store):
    setup_graph(store, snap([*items_t1(), cxr("it-cxr-a")], ex.T2_TIME), Stage.T2, medgemma_profile())
    model = SpecialistModel()  # scripted ModelPort: a ReaderResponse for the CXR, canned replies elsewhere
    assert run(store, model) is GraphStatus.WAITING_CONFIRMATION
    provider, inputs = model.seen["read_cxr_it-cxr-a"]
    assert provider == MEDGEMMA_E4B and [i.item_id for i in inputs] == ["it-cxr-a"]
    assert store.run("g1", "read_cxr_it-cxr-a").status is NodeStatus.DONE
    (read,) = store.outputs_of("g1", "read_cxr_it-cxr-a")
    assert isinstance(read, Findings) and read.read_types == [TypeName.CXR_IMAGE] and read.cites == ["it-cxr-a"]
    assert all(o.cites for o in all_outputs(store))


def _node(provider) -> tuple[GraphNode, RunContext]:
    node = GraphNode(node_id="read_cxr_x", kind=NodeKind.READER_CXR, provider=provider, input_item_ids=["it-x"])
    return node, RunContext(graph_id="g", node_id=node.node_id, kind=NodeKind.READER_CXR, produced_at=AT,
                            id_prefix="o-g-read_cxr_x")


def _findings(ctx: RunContext, **kw) -> Findings:
    base = {"read_types": [TypeName.CXR_IMAGE], "cites": ["it-x"], "summary": "x", **kw}
    return Findings(output_id=f"{ctx.id_prefix}-findings", graph_id=ctx.graph_id, node_id=ctx.node_id,
                    produced_at=ctx.produced_at, data_policy=DataPolicy.EXTERNAL_ALLOWED, **base)


def test_every_image_check_still_applies_to_an_image_capable_own_model():
    def handler(**kw):
        class Reply:
            async def run_node(self, provider, ctx, inputs, *, max_calls=2, call_id_sink=None):
                return ModelResult(outputs=[_findings(ctx, **kw)], call_ids=["c1"])
        return OwnCXRReaderHandler(Reply())

    node, ctx = _node(MEDGEMMA_E4B)
    for kw, problem in (({"read_types": [TypeName.CXR_IMAGE, TypeName.LAB_SERIES]}, "read_types"),
                        ({"summary": " "}, "empty reading"),
                        ({"cites": ["it-other"]}, "other items")):
        res = asyncio.run(handler(**kw)(node, ctx, [cxr("it-x")]))
        assert isinstance(res, NodeFailure) and res.kind is FailureKind.INVALID_OUTPUT and problem in res.message
    for inputs in ([], [cxr("it-a"), cxr("it-b")]):
        res = asyncio.run(handler()(node, ctx, inputs))
        assert isinstance(res, NodeFailure) and res.kind is FailureKind.INVALID_INPUT
    ok = asyncio.run(handler(cites=[])(node, ctx, [cxr("it-x")]))
    assert not isinstance(ok, NodeFailure) and ok.outputs[0].cites == ["it-x"]


def test_an_own_model_without_image_input_keeps_the_deferred_refusal():
    node, ctx = _node(OWN_DEV)
    res = asyncio.run(t2_registry(SpecialistModel()).run(node, ctx, [cxr("it-x")]))
    assert isinstance(res, NodeFailure) and res.kind is FailureKind.UNSUPPORTED and res.message == OWN_IMAGE_DEFERRED
