"""Compiler (S1-R65): stage selection, stage templates, validation."""

from __future__ import annotations

import random
from datetime import timedelta

import pytest
from conftest import EXT_TEXT, EXT_VISION, SYN, cxr, identity, items_t1, lab, profile_with, snap, vitals
from medx_contracts import examples as ex
from medx_contracts.api import RegenerateRequest
from medx_contracts.common import Source, SourceKind, TypeName
from medx_contracts.data import ClinicalText, MedicationList, MedicationListKind, TextKind
from medx_contracts.graph import ProviderRef
from medx_contracts.nodes import NodeKind, ProviderKind
from medx_contracts.snapshot import build_snapshot
from pydantic import ValidationError

from medx_graph import (
    CompileError,
    ProviderProfile,
    Stage,
    compile_graph,
    compile_regeneration,
    demo_profile,
    select_stage,
    stage_of,
    validate_graph,
)
from medx_graph.compiler import image_reader_id
from medx_graph.profiles import OWN_DEV


def shape(graph):
    nodes = sorted((n.node_id, n.kind, tuple(n.input_item_ids), n.task, n.reviewer_role) for n in graph.nodes)
    return nodes, {(e.source, e.target, e.type) for e in graph.edges}


def has_alert_edge(graph) -> bool:
    cp = next(n.node_id for n in graph.nodes if n.kind is NodeKind.HUMAN_CHECKPOINT)
    return any(e.source == "red_flag" and e.target == cp and e.type is TypeName.ALERTS for e in graph.edges)


def compile_at(items, stage=Stage.T1, at=ex.T1_TIME, profile=None, **kw):
    return compile_graph(snap(items, at), stage, profile or demo_profile(), identity(at=at), **kw)


# ---------------------------------------------------------------- stage selection


def test_select_stage():
    by_id = {i.item_id: i for i in ex.journey_items()}
    assert select_stage(by_id["it-intake"]) is Stage.T1
    assert select_stage(by_id["it-vitals"]) is Stage.T1
    assert select_stage(by_id["it-cbc"]) is Stage.T2
    assert select_stage(by_id["it-cxr"]) is Stage.T2
    assert select_stage(by_id["it-new-orders"]) is Stage.T3
    assert select_stage(by_id["it-home-meds"]) is None  # a prior list alone starts no T3
    assert select_stage(by_id["it-t1-confirm"]) is None  # DESIGN.md C4
    note = by_id["it-intake"].model_copy(update={"kind": TextKind.CLINICAL_NOTE})
    assert select_stage(note) is None


# ---------------------------------------------------------------- templates match the contract examples


@pytest.mark.parametrize("example, stage", [(ex.demo_t1_graph, Stage.T1), (ex.demo_t3_graph, Stage.T3)])
def test_t1_and_t3_match_contract_examples_except_model_readers_into_red_flag(example, stage):
    expected, snapshot = example()
    graph = compile_graph(snapshot, stage, demo_profile(), identity(at=snapshot.assessment_time))
    nodes, edges = shape(expected)
    # Divergence on purpose: Red-flag has raw vitals here, so no model Reader is wired into it.
    assert shape(graph) == (nodes, {e for e in edges if not (e[0] == "read_text" and e[1] == "red_flag")})
    assert ("read_text", "red_flag", TypeName.FINDINGS) in edges
    assert graph.snapshot_hash == snapshot.content_hash()
    assert stage_of(graph) is stage


def test_t2_from_examples_splits_vitals_and_labs_and_names_image_readers_by_item():
    _, snapshot = ex.demo_t2_graph()
    graph = compile_graph(snapshot, Stage.T2, demo_profile(), identity(at=ex.T2_TIME))
    nodes = {n.node_id: n for n in graph.nodes}
    assert nodes["read_text"].input_item_ids == ["it-intake", "it-t1-confirm"]  # C4: T1 decision flows forward
    assert nodes["read_vitals"].input_item_ids == ["it-vitals"]
    assert nodes["read_labs"].input_item_ids == ["it-cbc"]
    assert nodes["read_cxr_it-cxr"].input_item_ids == ["it-cxr"]
    assert "it-new-orders" not in {i for n in graph.nodes for i in n.input_item_ids}  # after T2 time
    edges = shape(graph)[1]
    assert nodes["read_cxr_it-cxr"].provider.kind is ProviderKind.SPECIALIST_MODEL  # demo: the CXR specialist
    assert ("read_cxr_it-cxr", "reasoning", TypeName.FINDINGS) in edges
    assert ("read_cxr_it-cxr", "red_flag", TypeName.FINDINGS) not in edges  # a model Reader never feeds Red-flag
    assert {t for s, t2, t in edges if s == "reasoning"} == {
        TypeName.CASE_SUMMARY, TypeName.CARE_SUGGESTION, TypeName.ABSTENTION}
    assert nodes["doctor_check"].reviewer_role.value == "doctor"


def test_t2_lab_only():
    graph = compile_at([*items_t1(), lab()], Stage.T2, at=ex.T2_TIME)
    assert [n.node_id for n in graph.nodes] == [
        "read_text", "read_vitals", "read_labs", "red_flag", "reasoning", "doctor_check"]
    assert has_alert_edge(graph)


def test_red_flag_is_fed_only_by_raw_vitals_and_rules_readers():
    profile = profile_with(reader_cxr=EXT_VISION)
    graph = compile_at([*items_t1(), lab(), cxr("it-cxr-a"), cxr("it-cxr-b")], Stage.T2, at=ex.T2_TIME,
                       profile=profile)
    edges = shape(graph)[1]
    assert {s for s, t, _ in edges if t == "red_flag"} == {"read_vitals", "read_labs"}  # rules only
    assert graph.node("red_flag").input_item_ids == ["it-vitals", "it-intake"]  # raw vitals and patient words
    for nid in ("read_cxr_it-cxr-a", "read_cxr_it-cxr-b"):
        assert (nid, "reasoning", TypeName.FINDINGS) in edges


def test_t3_uses_every_encounter_order_prior_list_and_intake():
    items = ex.journey_items()
    second = MedicationList(item_id="it-orders-2", patient_id=ex.PATIENT, encounter_id=ex.ENCOUNTER,
                            available_at=ex.T3_TIME, source=SYN, list_kind=MedicationListKind.NEW_ORDER, entries=[])
    graph = compile_at([*items, second], Stage.T3, at=ex.T3_TIME, order_item_ids=["it-orders-2"])
    pharma = graph.node("pharma")
    # Earlier new orders stay in, so a duplicate split over two orders is found (graph-review, 18 Nov).
    assert pharma.input_item_ids == ["it-new-orders", "it-orders-2", "it-home-meds"]
    assert graph.node("pharmacist_check").reviewer_role.value == "pharmacist"
    assert has_alert_edge(graph)
    with pytest.raises(CompileError, match="new-order"):
        compile_at(items, Stage.T3, at=ex.T2_TIME)  # orders not available yet


# ---------------------------------------------------------------- variations


def test_missing_intake_still_compiles_for_the_abstention_path():
    items = [i for i in items_t1() if i.item_id != "it-intake"]
    graph = compile_at(items)
    ids = [n.node_id for n in graph.nodes]
    assert ids == ["read_vitals", "red_flag", "reasoning", "nurse_check"]
    assert graph.node("red_flag").input_item_ids == ["it-vitals"]
    assert has_alert_edge(graph)


def test_missing_vitals_leaves_red_flag_without_input_but_still_in_the_graph():
    """Contract 1.1.1: Red-flag may have no input (it raises a coverage Alert). No model Reader is
    wired into it just to give it one."""
    items = [i for i in items_t1() if i.item_id != "it-vitals"]
    graph = compile_at(items)
    assert [n.node_id for n in graph.nodes] == ["read_text", "red_flag", "reasoning", "nurse_check"]
    assert graph.node("red_flag").input_item_ids == ["it-intake"]  # the raw intake, for the symptom rules
    assert not [e for e in graph.edges if e.target == "red_flag"]
    assert has_alert_edge(graph)


def test_t3_on_a_new_order_alone_compiles():
    """graph-review 20 Nov P1: no vitals and no intake text used to fail T3 with 'red_flag: has no input'."""
    orders = [i for i in ex.journey_items() if i.item_id == "it-new-orders"]
    graph = compile_at(orders, Stage.T3, at=ex.T3_TIME)
    assert [n.node_id for n in graph.nodes] == ["red_flag", "pharma", "pharmacist_check"]
    assert has_alert_edge(graph)


def test_cutoff_time_and_encounter_exclude_items():
    later_vitals = vitals("it-v-late", minutes=12, spo2=80)
    other_visit = vitals("it-v-old", minutes=-60 * 24, heart_rate=150).model_copy(update={"encounter_id": "e-old"})
    graph = compile_at([*items_t1(), later_vitals, other_visit])
    used = {i for n in graph.nodes for i in n.input_item_ids}
    assert used == {"it-intake", "it-vitals"}

    early = compile_at(items_t1(), at=ex.T0 + timedelta(minutes=5))  # intake available at +8 min
    assert "read_text" not in [n.node_id for n in early.nodes]


def test_ids_and_wiring_are_stable():
    items = [*ex.journey_items(), cxr("it-cxr-b")]
    a = compile_at(items, Stage.T2, at=ex.T2_TIME)
    random.Random(7).shuffle(items)
    b = compile_at(items, Stage.T2, at=ex.T2_TIME)
    assert a.model_dump() == b.model_dump()
    assert [e.source for e in a.edges] == sorted(e.source for e in a.edges)


def test_red_flag_to_checkpoint_edge_in_every_stage():
    items = ex.journey_items()
    for stage, at in ((Stage.T1, ex.T1_TIME), (Stage.T2, ex.T2_TIME), (Stage.T3, ex.T3_TIME)):
        assert has_alert_edge(compile_at(items, stage, at=at))


# ---------------------------------------------------------------- invalid bindings


def test_profile_rejects_a_provider_the_node_library_forbids():
    bad = dict(demo_profile().defaults)
    bad["red_flag"] = ProviderRef(kind=ProviderKind.OWN_MODEL, name="base-model-dev")
    with pytest.raises(ValidationError, match="not allowed for red_flag"):
        ProviderProfile(name="bad", defaults=bad)
    with pytest.raises(ValidationError, match="unknown slot"):
        ProviderProfile(name="bad", defaults={"reader_xray": EXT_VISION})


def test_image_tokens_to_an_external_reasoning_node_is_rejected():
    profile = profile_with(reasoning__care=EXT_TEXT, reader_cxr=OWN_DEV)  # own-model CXR Reader -> ImageTokens
    with pytest.raises(CompileError, match="ImageTokens"):
        compile_at(ex.journey_items(), Stage.T2, at=ex.T2_TIME, profile=profile)


def test_local_only_data_never_compiles_to_an_external_provider():
    mimic = ClinicalText(item_id="it-mimic", patient_id=ex.PATIENT, encounter_id=ex.ENCOUNTER,
                         available_at=ex.T0, source=Source(kind=SourceKind.MIMIC_IV_ED), kind=TextKind.CHIEF_COMPLAINT,
                         text="synthetic stand-in for a restricted note")
    with pytest.raises(CompileError, match="local_only"):
        compile_at([*items_t1(), mimic], profile=profile_with(reader_text=EXT_TEXT))


def test_image_reader_id_is_safe_and_distinct():
    assert image_reader_id("read_cxr", "it-cxr") == "read_cxr_it-cxr"
    a, b = image_reader_id("read_cxr", "a:b"), image_reader_id("read_cxr", "a/b")
    assert ":" not in a and a != b


def test_snapshot_from_another_patient_is_caught():
    _, snapshot = ex.demo_t1_graph()
    graph = compile_graph(snapshot, Stage.T1, demo_profile(), identity())
    other = build_snapshot([], "p-other", ex.T1_TIME, ex.ENCOUNTER)
    assert any("different patients" in p for p in validate_graph(graph, other))
    assert not validate_graph(graph, snapshot)


def test_chief_complaint_and_intake_both_read_by_reader_text():
    cc = ClinicalText(item_id="it-cc", patient_id=ex.PATIENT, encounter_id=ex.ENCOUNTER, available_at=ex.T0,
                      source=SYN, kind=TextKind.CHIEF_COMPLAINT, text="synthetic complaint")
    graph = compile_at([*items_t1(), cc])
    assert graph.node("read_text").input_item_ids == ["it-cc", "it-intake"]


def test_t3_replacement_chain_only_applies_as_items_become_available():
    items = ex.journey_items()
    initial = next(i for i in items if i.item_id == "it-new-orders")
    later = ex.T3_TIME + timedelta(minutes=1)
    latest = later + timedelta(minutes=1)
    unrelated = initial.model_copy(update={"item_id": "unrelated"})
    second = initial.model_copy(update={"item_id": "second", "supersedes_item_id": initial.item_id,
                                        "available_at": later})
    third = second.model_copy(update={"item_id": "third", "supersedes_item_id": second.item_id,
                                      "available_at": latest})
    for at, active in [(ex.T3_TIME, initial), (later, second), (latest, third)]:
        g = compile_at([*items, unrelated, second, third], Stage.T3, at=at, order_item_ids=[active.item_id])
        assert set(g.node("pharma").input_item_ids) == {active.item_id, "unrelated", "it-home-meds"}
        snapshot = snap([*items, unrelated, second, third], at)
        child = compile_regeneration(g, snapshot, RegenerateRequest(remove_node_ids=["read_text"]),
                                     demo_profile(), identity("child", at))
        assert child.node("pharma").input_item_ids == g.node("pharma").input_item_ids


def test_t3_history_is_patient_wide_and_ordered_by_assessment_as_of_the_order():
    from medx_contracts import AllergyHistory

    base = {"patient_id": ex.PATIENT, "encounter_id": "previous", "source": {"kind": "staff_entry"},
                "data_policy": "local_only", "available_at": ex.T3_TIME}
    positive = AllergyHistory(**base, item_id="known", event_time=ex.T2_TIME, status="present", allergens=["x"])
    late_old = AllergyHistory(**base, item_id="backfilled", event_time=ex.T1_TIME, status="confirmed_none")
    unknown = AllergyHistory(**base, item_id="current", status="unknown")
    future = positive.model_copy(update={"item_id": "future", "available_at": ex.T3_TIME + timedelta(minutes=1)})
    graph = compile_at([*ex.journey_items(), positive, late_old, future, unknown], Stage.T3, at=ex.T3_TIME)
    assert graph.node("pharma").input_item_ids == ["it-new-orders", "it-home-meds", "current", "known"]
