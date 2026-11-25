"""Regenerate compile (S1-R68): Provider swap, Reader removal (Ablation), rewiring, rejection."""

from __future__ import annotations

import pytest
from conftest import EXT_TEXT, EXT_VISION, identity, items_t1, profile_with, snap
from medx_contracts import examples as ex
from medx_contracts.api import RegenerateRequest
from medx_contracts.common import TypeName
from medx_contracts.graph import GraphReason, ProviderRef
from medx_contracts.nodes import ProviderKind

from medx_graph import CompileError, Stage, compile_graph, compile_regeneration
from medx_graph.profiles import OWN_DEV


def parent_t1(items=None, profile=None):
    snapshot = snap(items or items_t1())
    profile = profile or profile_with()
    return compile_graph(snapshot, Stage.T1, profile, identity("g-parent")), snapshot, profile


def regen(parent, snapshot, profile, graph_id="g-child", **request):
    return compile_regeneration(parent, snapshot, RegenerateRequest(**request), profile, identity(graph_id))


def edges(graph):
    return {(e.source, e.target, e.type) for e in graph.edges}


def test_provider_override_makes_a_new_version_with_the_same_shape():
    parent, snapshot, profile = parent_t1()
    child = regen(parent, snapshot, profile, provider_overrides={"reasoning": EXT_TEXT})
    assert (child.version, child.parent_graph_id, child.reason) == (2, "g-parent", GraphReason.REGENERATE)
    assert child.node("reasoning").provider == EXT_TEXT
    assert [n.node_id for n in child.nodes] == [n.node_id for n in parent.nodes]
    assert edges(child) == edges(parent)
    assert child.snapshot_hash == parent.snapshot_hash and child.assessment_time == parent.assessment_time


def test_unapproved_or_illegal_override_is_rejected():
    parent, snapshot, profile = parent_t1()
    other = ProviderRef(kind=ProviderKind.EXTERNAL_MODEL, name="external:unlisted", deterministic=False)
    with pytest.raises(CompileError, match="not approved"):
        regen(parent, snapshot, profile, provider_overrides={"reasoning": other})
    with pytest.raises(CompileError, match="reviewer"):
        regen(parent, snapshot, profile, provider_overrides={"nurse_check": EXT_TEXT})
    with pytest.raises(CompileError, match="not a node"):
        regen(parent, snapshot, profile, provider_overrides={"nope": EXT_TEXT})


def test_reader_removal_is_an_ablation_and_rewires():
    parent, snapshot, profile = parent_t1()
    child = regen(parent, snapshot, profile, remove_node_ids=["read_vitals"])
    assert child.reason is GraphReason.ABLATION and child.removed_node_ids == ["read_vitals"]
    assert "read_vitals" not in {e.source for e in child.edges}
    assert child.node("red_flag").input_item_ids == ["it-vitals", "it-intake"]  # safety still reads raw inputs
    assert ("red_flag", "nurse_check", TypeName.ALERTS) in edges(child)


def test_only_readers_can_be_removed():
    parent, snapshot, profile = parent_t1()
    for nid in ("red_flag", "reasoning", "nurse_check"):
        with pytest.raises(CompileError, match="only Reader nodes"):
            regen(parent, snapshot, profile, remove_node_ids=[nid])


def test_ablation_may_leave_red_flag_without_input():
    """Contract 1.1.1: Red-flag with no input still runs and raises a coverage Alert."""
    parent, snapshot, profile = parent_t1([i for i in items_t1() if i.item_id != "it-vitals"])
    child = regen(parent, snapshot, profile, remove_node_ids=["read_text"])
    assert "red_flag" in {n.node_id for n in child.nodes}


def test_removed_lists_only_this_versions_removals_and_version_is_depth():
    parent, snapshot, profile = parent_t1()
    child = regen(parent, snapshot, profile, remove_node_ids=["read_text"])
    grandchild = regen(child, snapshot, profile, graph_id="g-grandchild", provider_overrides={"reasoning": EXT_TEXT})
    assert grandchild.version == 3 and grandchild.parent_graph_id == "g-child"
    # The earlier removal stays in effect (the node is gone) but is recorded on the child, not here.
    assert grandchild.reason is GraphReason.REGENERATE and grandchild.removed_node_ids == []
    assert "read_text" not in {n.node_id for n in grandchild.nodes}
    great = regen(grandchild, snapshot, profile, graph_id="g-great", remove_node_ids=["read_vitals"])
    assert great.reason is GraphReason.ABLATION and great.removed_node_ids == ["read_vitals"]


def test_swapping_an_image_reader_rewires_its_output_type():
    _, snapshot = ex.demo_t2_graph()
    profile = profile_with(reader_cxr=OWN_DEV)  # own-model Encoder -> ImageTokens
    parent = compile_graph(snapshot, Stage.T2, profile, identity("g-parent", ex.T2_TIME))
    child = regen(parent, snapshot, profile, provider_overrides={"read_cxr_it-cxr": EXT_VISION})
    assert ("read_cxr_it-cxr", "reasoning", TypeName.IMAGE_TOKENS) in edges(parent)
    assert ("read_cxr_it-cxr", "reasoning", TypeName.FINDINGS) in edges(child)
    assert ("read_cxr_it-cxr", "red_flag", TypeName.FINDINGS) not in edges(child)  # a model: never into Red-flag


def test_regeneration_uses_the_parents_snapshot():
    parent, _snapshot, profile = parent_t1()
    other = snap(items_t1(), at=ex.T2_TIME)
    with pytest.raises(CompileError, match="snapshot"):
        compile_regeneration(parent, other, RegenerateRequest(provider_overrides={"reasoning": EXT_TEXT}), profile,
                             identity("g-child"))
