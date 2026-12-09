from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import TypeAdapter, ValidationError

from medx_contracts import (
    MANDATORY_NODES,
    Abstention,
    CacheKey,
    CaseGraph,
    CaseSummary,
    ConfirmedResult,
    CXRImage,
    DataPolicy,
    Decision,
    Edge,
    FileRef,
    GraphNode,
    ImageTokens,
    LabResult,
    NewDataItem,
    NodeKind,
    NodeOutput,
    OutputReview,
    PatientDataItem,
    ProviderKind,
    ProviderRef,
    ReasoningTask,
    Snapshot,
    Source,
    SourceKind,
    StaffRole,
    TypeName,
    Vitals,
    build_snapshot,
    check_graph,
    check_output,
    missing_for_task,
    read_types_of,
)
from medx_contracts.common import ImageFormat
from medx_contracts.examples import (
    T1_TIME,
    T2_TIME,
    T3_TIME,
    demo_items,
    demo_t1_confirmation,
    demo_t1_graph,
    demo_t1_outputs,
    demo_t2_graph,
    demo_t3_graph,
    snapshot_at,
)
from medx_contracts.nodes import accepts, produces

BKK = timezone(timedelta(hours=7))
NOW = datetime(2026, 11, 12, 10, 0, tzinfo=BKK)
items_adapter = TypeAdapter(list[PatientDataItem])
output_adapter = TypeAdapter(NodeOutput)


def vitals(**kw):
    base = {
        "item_id": "v1",
        "patient_id": "p1",
        "available_at": NOW,
        "source": Source(kind=SourceKind.SYNTHETIC),
        "heart_rate": 80,
    }
    base.update(kw)
    return Vitals(**base)


# ------------------------------------------------------------ data items


def test_items_round_trip_through_json():
    items = demo_items()
    raw = items_adapter.dump_json(items)
    again = items_adapter.validate_json(raw)
    assert [type(i) for i in again] == [type(i) for i in items]
    assert again == items


def test_naive_datetime_rejected():
    with pytest.raises(ValidationError):
        vitals(available_at=datetime(2026, 11, 12, 10, 0))


def test_event_time_after_available_rejected():
    with pytest.raises(ValidationError, match="event_time"):
        vitals(event_time=NOW + timedelta(minutes=1))


def test_unknown_field_rejected():
    with pytest.raises(ValidationError):
        vitals(heartrate=80)


def test_mimic_is_always_local_only():
    v = vitals(source=Source(kind=SourceKind.MIMIC_IV_ED, table="ed/vitalsign"))
    assert v.data_policy is DataPolicy.LOCAL_ONLY
    with pytest.raises(ValidationError, match="restricted"):
        vitals(source=Source(kind=SourceKind.MIMIC_IV_ED), data_policy=DataPolicy.EXTERNAL_ALLOWED)


def test_synthetic_defaults_to_external_allowed():
    assert vitals().data_policy is DataPolicy.EXTERNAL_ALLOWED


def test_empty_vitals_rejected():
    with pytest.raises(ValidationError, match="no measurements"):
        vitals(heart_rate=None)


# ------------------------------------------------------------ snapshot


def test_snapshot_only_contains_available_items():
    t1, t2, t3 = snapshot_at(T1_TIME), snapshot_at(T2_TIME), snapshot_at(T3_TIME)
    assert t1.item_ids == {"it-home-meds", "it-intake", "it-vitals"}
    assert t2.item_ids == t1.item_ids | {"it-cxr", "it-cbc"}
    assert t3.item_ids == t2.item_ids | {"it-new-orders"}


def test_snapshot_rejects_future_item():
    with pytest.raises(ValidationError, match="leakage"):
        Snapshot(patient_id="p1", assessment_time=NOW, items=[vitals(available_at=NOW + timedelta(seconds=1))])


def test_snapshot_rejects_other_patient():
    with pytest.raises(ValidationError, match="belongs to patient"):
        Snapshot(patient_id="p2", assessment_time=NOW, items=[vitals()])


def test_snapshot_hash_is_order_independent():
    items = demo_items()
    a = build_snapshot(items, "p-demo-001", T3_TIME)
    b = build_snapshot(list(reversed(items)), "p-demo-001", T3_TIME)
    assert a.content_hash() == b.content_hash()
    assert a.content_hash() != build_snapshot(items, "p-demo-001", T1_TIME).content_hash()


def test_snapshot_policy_is_most_restrictive():
    snap = Snapshot(
        patient_id="p1",
        assessment_time=NOW,
        items=[vitals(), vitals(item_id="v2", source=Source(kind=SourceKind.MIMIC_IV_ED))],
    )
    assert snap.data_policy is DataPolicy.LOCAL_ONLY


# ------------------------------------------------------------ node library


def test_mandatory_nodes_match_proposal():
    assert MANDATORY_NODES == {NodeKind.RED_FLAG, NodeKind.HUMAN_CHECKPOINT}


def test_image_tokens_only_from_own_encoder():
    assert produces(NodeKind.READER_CXR, ProviderKind.OWN_MODEL) == {TypeName.IMAGE_TOKENS}
    assert produces(NodeKind.READER_CXR, ProviderKind.EXTERNAL_MODEL) == {TypeName.FINDINGS}
    assert TypeName.IMAGE_TOKENS in accepts(NodeKind.REASONING, ProviderKind.OWN_MODEL)
    assert TypeName.IMAGE_TOKENS not in accepts(NodeKind.REASONING, ProviderKind.EXTERNAL_MODEL)
    assert TypeName.IMAGE_TOKENS not in accepts(NodeKind.RED_FLAG, ProviderKind.RULES)


# ------------------------------------------------------------ graph checks


def test_demo_t1_graph_is_valid():
    graph, snap = demo_t1_graph()
    assert check_graph(graph, snap) == []


def test_missing_mandatory_node_detected():
    graph, snap = demo_t1_graph()
    broken = graph.model_copy(
        update={
            "nodes": [n for n in graph.nodes if n.kind is not NodeKind.RED_FLAG],
            "edges": [e for e in graph.edges if "red_flag" not in (e.source, e.target)],
        }
    )
    assert "mandatory node missing: red_flag" in check_graph(broken, snap)


def test_cycle_detected():
    graph, snap = demo_t1_graph()
    cyclic = graph.model_copy(
        update={"edges": graph.edges + [Edge(source="reasoning", target="read_text", type=TypeName.FINDINGS)]}
    )
    assert "graph has a cycle" in check_graph(cyclic, snap)


def test_cxr_own_encoder_cannot_feed_red_flag():
    """Decision log: no CXR -> Red-flag edge, because the internal Encoder outputs ImageTokens."""
    graph, snap = snapshot_graph_with_cxr()
    problems = check_graph(graph, snap)
    assert any("does not produce Findings" in p for p in problems)
    assert any("does not accept ImageTokens" in p for p in problems)


def test_own_model_that_takes_images_reads_a_cxr_into_findings():
    """An own model whose ProviderRef says `image_input` makes Findings for Reader: CXR, not ImageTokens."""
    from medx_contracts.nodes import IMAGE_INPUT_PARAM, takes_images

    graph, snap = demo_t2_graph()
    capable = ProviderRef(kind=ProviderKind.OWN_MODEL, name="medgemma-2-e4b", params={IMAGE_INPUT_PARAM: True})
    assert takes_images(capable.params) and not takes_images({}) and not takes_images({IMAGE_INPUT_PARAM: "true"})
    assert not takes_images(None)

    def with_cxr(provider, edge_type):
        nodes = [n.model_copy(update={"provider": provider}) if n.node_id == "read_cxr" else n for n in graph.nodes]
        edges = [e.model_copy(update={"type": edge_type}) if e.source == "read_cxr" else e for e in graph.edges]
        return graph.model_copy(update={"nodes": nodes, "edges": edges})

    assert check_graph(with_cxr(graph.nodes[0].provider, TypeName.IMAGE_TOKENS), snap) == []  # the plain own model
    assert check_graph(with_cxr(capable, TypeName.FINDINGS), snap) == []
    assert any("does not produce ImageTokens" in p for p in check_graph(with_cxr(capable, TypeName.IMAGE_TOKENS), snap))
    assert any("does not produce Findings" in p
               for p in check_graph(with_cxr(graph.nodes[0].provider, TypeName.FINDINGS), snap))
    ct = NodeKind.READER_CT_MRI
    assert produces(ct, ProviderKind.OWN_MODEL, params=capable.params) == {TypeName.IMAGE_TOKENS}  # 3D stays deferred


def snapshot_graph_with_cxr():
    graph, _ = demo_t1_graph()
    snap = snapshot_at(T2_TIME)
    nodes = graph.nodes + [
        GraphNode(
            node_id="read_cxr",
            kind=NodeKind.READER_CXR,
            provider=ProviderRef(kind=ProviderKind.OWN_MODEL, name="enc"),
            input_item_ids=["it-cxr"],
        )
    ]
    edges = graph.edges + [
        Edge(source="read_cxr", target="red_flag", type=TypeName.FINDINGS),
        Edge(source="read_cxr", target="red_flag", type=TypeName.IMAGE_TOKENS),
    ]
    return (
        graph.model_copy(
            update={
                "nodes": nodes,
                "edges": edges,
                "assessment_time": T2_TIME,
                "snapshot_hash": snap.content_hash(),
            }
        ),
        snap,
    )


def test_item_from_outside_snapshot_detected():
    graph, snap = demo_t1_graph()
    nodes = [
        n.model_copy(update={"input_item_ids": ["it-new-orders"]}) if n.node_id == "read_text" else n
        for n in graph.nodes
    ]
    problems = check_graph(graph.model_copy(update={"nodes": nodes}), snap)
    assert any("not in the snapshot" in p for p in problems)


def test_provider_not_allowed_detected():
    graph, snap = demo_t1_graph()
    nodes = [
        n.model_copy(update={"provider": ProviderRef(kind=ProviderKind.EXTERNAL_MODEL, name="x")})
        if n.node_id == "red_flag"
        else n
        for n in graph.nodes
    ]
    assert any("not allowed for red_flag" in p for p in check_graph(graph.model_copy(update={"nodes": nodes}), snap))


def test_reasoning_node_requires_task():
    with pytest.raises(ValidationError, match="task"):
        GraphNode(node_id="r", kind=NodeKind.REASONING, provider=ProviderRef(kind=ProviderKind.OWN_MODEL, name="m"))


# ------------------------------------------------------------ outputs


def out_base(**kw):
    base = {"output_id": "o1", "graph_id": "g", "node_id": "n", "produced_at": NOW, "data_policy": DataPolicy.EXTERNAL_ALLOWED}
    base.update(kw)
    return base


def test_reasoning_output_must_cite():
    with pytest.raises(ValidationError, match="cite"):
        CaseSummary(**out_base(summary="x"))
    assert CaseSummary(**out_base(summary="x", cites=["it-intake"]))


def test_abstention_lists_missing_data():
    with pytest.raises(ValidationError):
        Abstention(**out_base(reason="no labs", missing_data=[]))


TOKENS = {"source_item_id": "i", "read_type": TypeName.CXR_IMAGE, "encoder": "e", "encoder_version": "1", "n_tokens": 256, "tensor_uri": "file://t"}


def test_image_tokens_must_be_local():
    with pytest.raises(ValidationError, match="local_only"):
        ImageTokens(**out_base(**TOKENS, tensor_sha256="a" * 64))


def test_image_tokens_need_content_digest():
    with pytest.raises(ValidationError, match="tensor_sha256"):
        ImageTokens(**out_base(**TOKENS, data_policy=DataPolicy.LOCAL_ONLY))


def test_output_union_dispatch():
    o = output_adapter.validate_python(
        {**out_base(summary="s", cites=["a"]), "output_type": "CaseSummary", "produced_at": NOW.isoformat()}
    )
    assert isinstance(o, CaseSummary)


# ------------------------------------------------------------ confirmations


def summary_out(**kw):
    return CaseSummary(**out_base(summary="x", cites=["a"], **kw))


def review(decision=Decision.CONFIRM, final_output="default", output_id="o1", output_type=TypeName.CASE_SUMMARY):
    if final_output == "default":
        final_output = summary_out() if decision is Decision.CONFIRM else None
    return OutputReview(output_id=output_id, output_type=output_type, decision=decision, final_output=final_output)


def confirmed(reviews=None, **kw):
    base = {
        "item_id": "c1",
        "patient_id": "p1",
        "available_at": NOW,
        "source": Source(kind=SourceKind.HUMAN_CHECKPOINT),
        "graph_id": "g",
        "checkpoint_node_id": "nurse_check",
        "actor_id": "nurse-1",
        "actor_role": StaffRole.NURSE,
        "data_policy": DataPolicy.EXTERNAL_ALLOWED,
        "reviews": reviews if reviews is not None else [review()],
    }
    base.update(kw)
    return ConfirmedResult(**base)


def test_edit_requires_final_output():
    with pytest.raises(ValidationError, match="needs final_output"):
        review(Decision.EDIT)


def test_reject_has_no_final_output():
    assert review(Decision.REJECT).final_output is None
    with pytest.raises(ValidationError, match="no final_output"):
        review(Decision.REJECT, final_output=summary_out())


def test_confirm_keeps_original_and_edit_makes_new_output():
    """C1: originals are never changed; an edit is a new output of the same type."""
    with pytest.raises(ValidationError, match="must equal output_id"):
        review(Decision.CONFIRM, final_output=summary_out(output_id="o2"))
    with pytest.raises(ValidationError, match="new output_id"):
        review(Decision.EDIT, final_output=summary_out())
    with pytest.raises(ValidationError, match="reviewed output is"):
        review(Decision.EDIT, final_output=summary_out(output_id="o2"), output_type=TypeName.DEPARTMENT_SUGGESTION)
    assert review(Decision.EDIT, final_output=summary_out(output_id="o2")).final_output.output_id == "o2"


def test_one_review_per_output():
    with pytest.raises(ValidationError, match="reviewed once"):
        confirmed(reviews=[review(), review(Decision.REJECT)])


def test_accepted_skips_rejections():
    c = confirmed(reviews=[review(), review(Decision.REJECT, output_id="o9")])
    assert [o.output_id for o in c.accepted()] == ["o1"]


# --- Codex review #1: policy can't silently become external_allowed


def test_confirmation_needs_explicit_policy_even_when_rejected():
    with pytest.raises(ValidationError, match="explicit data_policy"):
        confirmed(reviews=[review(Decision.REJECT)], data_policy=None)


def test_confirmation_of_local_output_must_be_local():
    local = summary_out(data_policy=DataPolicy.LOCAL_ONLY)
    with pytest.raises(ValidationError, match="must be local_only"):
        confirmed(reviews=[review(final_output=local)])
    ok = confirmed(reviews=[review(final_output=local)], data_policy=DataPolicy.LOCAL_ONLY)
    assert ok.data_policy is DataPolicy.LOCAL_ONLY


def test_staff_entry_needs_explicit_policy():
    with pytest.raises(ValidationError, match="explicit data_policy"):
        vitals(source=Source(kind=SourceKind.STAFF_ENTRY))
    assert vitals(source=Source(kind=SourceKind.STAFF_ENTRY), data_policy=DataPolicy.EXTERNAL_ALLOWED)


@pytest.mark.parametrize("kind", [SourceKind.CT_RATE, SourceKind.BRATS])
def test_public_imaging_sets_default_local_only(kind):
    """C9: licence for external APIs not checked yet, so local_only unless stated."""
    assert vitals(source=Source(kind=kind)).data_policy is DataPolicy.LOCAL_ONLY
    assert vitals(source=Source(kind=kind), data_policy=DataPolicy.EXTERNAL_ALLOWED).data_policy is (
        DataPolicy.EXTERNAL_ALLOWED
    )


# --- Codex review #3: nested chronology


def test_confirmation_cannot_hold_future_output():
    future = summary_out(produced_at=NOW + timedelta(days=1))
    with pytest.raises(ValidationError, match="produced after"):
        confirmed(reviews=[review(final_output=future)])


def test_confirmation_accepts_output_reused_from_parent_graph():
    """Recheck #1: Regenerate reuses cached outputs from the parent graph; confirming them must work."""
    reused = summary_out(graph_id="g-parent")
    c = confirmed(reviews=[review(final_output=reused)], graph_id="g-child")
    assert c.accepted()[0].graph_id == "g-parent"


def test_lab_measured_after_reported_rejected():
    with pytest.raises(ValidationError, match="measured_at"):
        LabResult(name="x", value=1, measured_at=NOW + timedelta(hours=1), reported_at=NOW)


# --- Codex review #10: non-finite numbers


def test_nan_and_inf_rejected():
    with pytest.raises(ValidationError):
        LabResult(name="x", value=float("nan"), reported_at=NOW)
    with pytest.raises(ValidationError):
        vitals(heart_rate=float("inf"))


# --- Codex review #15: content identity for images


def test_image_item_needs_sha256():
    with pytest.raises(ValidationError, match="sha256"):
        CXRImage(
            item_id="x", patient_id="p1", available_at=NOW, source=Source(kind=SourceKind.SYNTHETIC),
            file=FileRef(uri="s3://b/x.png"), format=ImageFormat.PNG,
        )


# ------------------------------------------------------------ cache key


def test_cache_key_changes_with_provider():
    graph, _ = demo_t1_graph()
    node = graph.node("reasoning")
    a = CacheKey.for_node(node, "h").digest()
    assert a == CacheKey.for_node(node, "h").digest()
    swapped = node.model_copy(update={"provider": ProviderRef(kind=ProviderKind.EXTERNAL_MODEL, name="ext")})
    assert a != CacheKey.for_node(swapped, "h").digest()
    assert a != CacheKey.for_node(node, "other-input").digest()


# --- Codex review #2: T1 department result must not be reused for T2 care


def test_cache_key_includes_task():
    graph, _ = demo_t1_graph()
    dept = graph.node("reasoning")
    care = dept.model_copy(update={"task": ReasoningTask.CARE})
    assert CacheKey.for_node(dept, "h").digest() != CacheKey.for_node(care, "h").digest()


def test_cache_key_includes_provider_kind():
    graph, _ = demo_t1_graph()
    node = graph.node("reasoning")
    same_name = node.model_copy(update={"provider": node.provider.model_copy(update={"kind": ProviderKind.EXTERNAL_MODEL})})
    assert CacheKey.for_node(node, "h").digest() != CacheKey.for_node(same_name, "h").digest()


def test_human_checkpoints_are_not_cached():
    graph, _ = demo_t1_graph()
    with pytest.raises(ValueError, match="not cached"):
        CacheKey.for_node(graph.node("nurse_check"), "h")


# --- Codex review #9: hash must not depend on timezone representation


def test_snapshot_hash_ignores_timezone_offset():
    items = demo_items()
    bkk = build_snapshot(items, "p-demo-001", T1_TIME, "e-demo-001")
    utc_items = items_adapter.validate_python(
        [
            {k: (v.astimezone(UTC) if isinstance(v, datetime) else v) for k, v in i.model_dump().items()}
            for i in items
        ]
    )
    utc = build_snapshot(utc_items, "p-demo-001", T1_TIME.astimezone(UTC), "e-demo-001")
    assert bkk.content_hash() == utc.content_hash()


# ------------------------------------------------------------ graph wiring (Codex review #4, #12, #13, #14)


def test_graph_without_edges_is_invalid():
    graph, snap = demo_t1_graph()
    problems = check_graph(graph.model_copy(update={"edges": []}), snap)
    assert any("Alerts must go directly" in p for p in problems)
    assert any("does not lead to any human checkpoint" in p for p in problems)
    assert any("nurse_check: has no input" in p for p in problems)


def test_red_flag_must_alert_staff_directly():
    graph, snap = demo_t1_graph()
    edges = [e for e in graph.edges if not (e.source == "red_flag" and e.target == "nurse_check")]
    assert "red_flag: Alerts must go directly to every human checkpoint (missing nurse_check)" in check_graph(
        graph.model_copy(update={"edges": edges}), snap
    )


def test_abstention_must_reach_staff():
    graph, snap = demo_t1_graph()
    edges = [e for e in graph.edges if e.type is not TypeName.ABSTENTION]
    assert "reasoning: Abstention must be routed to a human checkpoint" in check_graph(
        graph.model_copy(update={"edges": edges}), snap
    )


def test_reasoning_result_must_reach_staff():
    """Recheck #3: routing only Abstention is not enough; the real answer must reach staff too."""
    graph, snap = demo_t1_graph()
    edges = [e for e in graph.edges if e.type is not TypeName.DEPARTMENT_SUGGESTION]
    assert "reasoning: DepartmentSuggestion must be routed to a human checkpoint" in check_graph(
        graph.model_copy(update={"edges": edges}), snap
    )


def test_department_node_cannot_send_care_suggestion():
    graph, snap = demo_t1_graph()
    edges = graph.edges + [Edge(source="reasoning", target="nurse_check", type=TypeName.CARE_SUGGESTION)]
    problems = check_graph(graph.model_copy(update={"edges": edges}), snap)
    assert any("does not produce CareSuggestion" in p for p in problems)


def test_encounter_mismatch_detected():
    graph, snap = demo_t1_graph()
    assert "graph and snapshot are for different encounters" in check_graph(
        graph.model_copy(update={"encounter_id": "e-other"}), snap
    )


def test_snapshot_keeps_earlier_visit_items():
    """Recheck #6: a prior medication list from an earlier visit stays in, with its own encounter."""
    old = vitals(item_id="old", encounter_id="e-previous", available_at=NOW - timedelta(days=90))
    snap = build_snapshot([old, vitals(encounter_id="e1")], "p1", NOW, "e1")
    assert snap.item_ids == {"old", "v1"}
    assert {i.encounter_id for i in snap.items} == {"e-previous", "e1"}


def test_ablation_records_node_ids():
    """Recheck #2: removing one of two CXR readers must be representable."""
    graph, _ = demo_t1_graph()
    base = {**graph.model_dump(), "reason": "ablation", "parent_graph_id": "g0"}
    ablated = CaseGraph.model_validate({**base, "removed_node_ids": ["read_cxr_1"]})
    assert ablated.removed_node_ids == ["read_cxr_1"]
    with pytest.raises(ValidationError, match="still in the graph"):
        CaseGraph.model_validate({**base, "removed_node_ids": ["read_text"]})
    with pytest.raises(ValidationError, match="must list removed_node_ids"):
        CaseGraph.model_validate(base)


# ------------------------------------------------------------ api


def test_openapi_builds():
    pytest.importorskip("fastapi")
    from medx_contracts.api import build_app

    spec = build_app().openapi()
    assert "/checkpoints/{checkpoint_id}/decision" in spec["paths"]
    assert "/graphs/{graph_id}/snapshot" in spec["paths"]
    assert "ClinicalText" in spec["components"]["schemas"]


def test_openapi_wire_details():
    """Codex review #8: SSE media type, required union tags, typed decision response."""
    pytest.importorskip("fastapi")
    from medx_contracts.api import build_app

    spec = build_app().openapi()
    events = spec["paths"]["/events"]["get"]["responses"]["200"]["content"]
    assert list(events) == ["text/event-stream"]
    assert "Event" in spec["components"]["schemas"]
    schemas = spec["components"]["schemas"]
    assert "data_type" in schemas["Vitals"]["required"]
    assert "output_type" in schemas["CaseSummary"]["required"]
    decision = spec["paths"]["/checkpoints/{checkpoint_id}/decision"]["post"]["responses"]["201"]
    assert decision["content"]["application/json"]["schema"]["$ref"].endswith("/ConfirmedResult")


def test_items_endpoint_rejects_confirmed_result():
    """Codex review #6: ConfirmedResult only comes from a checkpoint decision."""
    with pytest.raises(ValidationError):
        TypeAdapter(NewDataItem).validate_python(
            confirmed().model_dump()
        )


def test_decision_request_payload_rules():
    """Codex review #5, now per output (C1)."""
    from medx_contracts.api import DecisionRequest, ReviewRequest

    with pytest.raises(ValidationError, match="edit needs"):
        ReviewRequest(output_id="o1", decision="edit")
    with pytest.raises(ValidationError, match="new output_id"):
        ReviewRequest(output_id="o1", decision="edit", edited_output=summary_out())
    with pytest.raises(ValidationError, match="must not include"):
        ReviewRequest(output_id="o1", decision="reject", edited_output=summary_out(output_id="o2"))
    with pytest.raises(ValidationError, match="reviewed once"):
        DecisionRequest(reviews=[ReviewRequest(output_id="o1", decision="confirm")] * 2)
    with pytest.raises(ValidationError):
        DecisionRequest(reviews=[])
    assert DecisionRequest(
        reviews=[
            ReviewRequest(output_id="o1", decision="edit", edited_output=summary_out(output_id="o2")),
            ReviewRequest(output_id="o3", decision="reject"),
        ]
    )


def test_regenerate_targets_node_ids():
    """Codex review #14."""
    from medx_contracts.api import RegenerateRequest

    with pytest.raises(ValidationError, match="nothing to regenerate"):
        RegenerateRequest()
    with pytest.raises(ValidationError, match="both overridden and removed"):
        RegenerateRequest(
            provider_overrides={"read_cxr_1": ProviderRef(kind=ProviderKind.EXTERNAL_MODEL, name="x")},
            remove_node_ids=["read_cxr_1"],
        )


def test_password_whitespace_kept():
    """Codex review #18."""
    from medx_contracts.api import LoginRequest

    assert LoginRequest(username="u", password=" pass ").password == " pass "


# ------------------------------------------------------------ design decisions (DESIGN.md)


def test_journey_graphs_are_valid():
    for build in (demo_t1_graph, demo_t2_graph, demo_t3_graph):
        graph, snap = build()
        assert check_graph(graph, snap) == [], build.__name__


def test_t2_reads_the_nurse_decision():
    """C4: the T1 decision is patient data; T2's Reader: Text gets it, T1's snapshot does not."""
    graph, snap = demo_t2_graph()
    assert "it-t1-confirm" in graph.node("read_text").input_item_ids
    assert "it-t1-confirm" in {i.item_id for i in snap.items}
    assert "it-t1-confirm" not in {i.item_id for i in demo_t1_graph()[1].items}
    edited = demo_t1_confirmation().accepted()[-1]
    assert (edited.output_id, edited.department) == ("o-t1-dept-edit", "emergency")


def test_t3_has_no_reasoning_and_pharmacist_reviews():
    """C11."""
    graph, _ = demo_t3_graph()
    kinds = {n.kind for n in graph.nodes}
    assert NodeKind.REASONING not in kinds and NodeKind.PHARMA_AGENT in kinds
    assert graph.node("pharmacist_check").reviewer_role is StaffRole.PHARMACIST


def test_alerts_go_to_every_checkpoint():
    """C11: a second checkpoint without the red-flag edge is flagged."""
    graph, snap = demo_t3_graph()
    extra = GraphNode(
        node_id="doctor_check", kind=NodeKind.HUMAN_CHECKPOINT,
        provider=ProviderRef(kind=ProviderKind.HUMAN, name="doctor"), reviewer_role=StaffRole.DOCTOR,
    )
    g = graph.model_copy(update={
        "nodes": [*graph.nodes, extra],
        "edges": [*graph.edges, Edge(source="read_text", target="doctor_check", type="Findings")],
    })
    problems = check_graph(g, snap)
    assert "red_flag: Alerts must go directly to every human checkpoint (missing doctor_check)" in problems


def test_checkpoint_role_must_match_result():
    """A department suggestion is for the nurse; sending it to a doctor checkpoint is a wiring error."""
    graph, snap = demo_t1_graph()
    nodes = [
        n.model_copy(update={"reviewer_role": StaffRole.DOCTOR}) if n.node_id == "nurse_check" else n
        for n in graph.nodes
    ]
    problems = check_graph(graph.model_copy(update={"nodes": nodes}), snap)
    assert "reasoning->nurse_check: DepartmentSuggestion is reviewed by the nurse, not the doctor" in problems


def test_task_requirements():
    """C2: abstain by rule, per task."""
    T = TypeName
    assert missing_for_task(ReasoningTask.DEPARTMENT, {T.CLINICAL_TEXT, T.VITALS}) == []
    assert missing_for_task(ReasoningTask.DEPARTMENT, {T.CLINICAL_TEXT}) == ["vital signs (Vitals)"]
    assert missing_for_task(ReasoningTask.CARE, {T.CLINICAL_TEXT, T.VITALS}) == [
        "at least one test result (lab, X-ray, CT or MRI)"
    ]
    assert missing_for_task(ReasoningTask.CARE, {T.CLINICAL_TEXT, T.VITALS, T.CXR_IMAGE}) == []


def test_read_types_follow_reader_outputs():
    """After an ablation removes the CXR Reader, its type no longer counts as available."""
    out = demo_t1_outputs()
    tokens = ImageTokens(**out_base(**TOKENS, tensor_sha256="a" * 64, data_policy=DataPolicy.LOCAL_ONLY))
    both = read_types_of([out["read_text"], out["read_vitals"], tokens])
    assert both == {TypeName.CLINICAL_TEXT, TypeName.VITALS, TypeName.CXR_IMAGE}
    assert TypeName.CXR_IMAGE not in read_types_of([out["read_text"], out["read_vitals"]])


def test_check_output_on_demo_run():
    """C6: cites must be real inputs; local inputs make the output local."""
    items = {i.item_id: i for i in demo_items()}
    out = demo_t1_outputs()
    assert check_output(out["read_text"], [items["it-intake"]]) == []
    reasoning_inputs = [out["read_text"], out["read_vitals"], out["red_flag"]]
    assert check_output(out["department"], reasoning_inputs) == []
    assert "cites ids that were not among its inputs" in check_output(out["department"], [out["read_text"]])[0]
    local = items["it-intake"].model_copy(update={"data_policy": DataPolicy.LOCAL_ONLY})
    assert "must be local_only" in check_output(out["read_text"], [local])[0]


def test_voice_session_lifecycle():
    """C7."""
    from medx_contracts.api import VoiceMode, VoiceSession

    base = {"session_id": "s1", "patient_id": "p1", "mode": next(iter(VoiceMode)), "server_url": "wss://x",
            "expires_at": NOW}
    assert VoiceSession(**base, status="active", token="t")
    with pytest.raises(ValidationError, match="only returned for active"):
        VoiceSession(**base, status="extracting", token="t")
    with pytest.raises(ValidationError, match="result_item_id"):
        VoiceSession(**base, status="completed")
    with pytest.raises(ValidationError, match="error message"):
        VoiceSession(**base, status="failed")
    assert VoiceSession(**base, status="completed", result_item_id="it-intake")


def test_reader_metadata_must_match_inputs():
    """Codex round 3 #1: a Reader can't claim data it never read, so it can't dodge abstention."""
    items = {i.item_id: i for i in demo_items()}
    lying = demo_t1_outputs()["read_vitals"].model_copy(
        update={"read_types": [TypeName.CLINICAL_TEXT, TypeName.VITALS, TypeName.LAB_SERIES]}
    )
    assert "claims read_types it never received" in check_output(lying, [items["it-vitals"]])[0]
    tokens = ImageTokens(**out_base(**{**TOKENS, "source_item_id": "it-cxr"}, tensor_sha256="a" * 64,
                                    data_policy=DataPolicy.LOCAL_ONLY, cites=["it-cxr"]))
    assert check_output(tokens, [items["it-cxr"]]) == []
    assert "source_item_id" in check_output(tokens, [items["it-vitals"]])[-1]
    with pytest.raises(ValidationError):
        ImageTokens(**out_base(**{**TOKENS, "read_type": "ClinicalText"}, tensor_sha256="a" * 64,
                               data_policy=DataPolicy.LOCAL_ONLY))


def test_summary_must_reach_staff():
    """Codex round 3 #3."""
    graph, snap = demo_t1_graph()
    edges = [e for e in graph.edges if e.type is not TypeName.CASE_SUMMARY]
    assert "reasoning: CaseSummary must be routed to a human checkpoint" in check_graph(
        graph.model_copy(update={"edges": edges}), snap
    )


# ------------------------------------------------------------ model I/O (R24 target behaviours)

from medx_contracts.examples import journey_items
from medx_contracts.model_io import (
    AbstainResponse,
    RunContext,
    parse_response,
    render_inputs,
    response_schema,
    rule_abstention,
    to_outputs,
)


def _reasoning_ctx(task=ReasoningTask.DEPARTMENT):
    return RunContext(graph_id="g-x", node_id="reasoning", kind=NodeKind.REASONING, task=task,
                      produced_at=T1_TIME, id_prefix="o-x")


def test_prompt_shows_ids_to_cite_and_hides_bookkeeping():
    items = {i.item_id: i for i in journey_items()}
    text = render_inputs([items["it-intake"], items["it-cxr"], items["it-t1-confirm"]])
    assert "[it-intake] ClinicalText" in text and "[it-cxr] CXRImage (image attached)" in text
    assert '"department": "emergency"' in text and "DepartmentSuggestion" in text
    assert "patient_id" not in text and "data_policy" not in text


def test_department_response_becomes_summary_and_suggestion():
    out = demo_t1_outputs()
    inputs = [out["read_text"], out["read_vitals"], out["red_flag"]]
    raw = '{"status":"ok","summary":"s","department":"emergency","rationale":"r","cites":["o-t1-text","it-vitals"]}'
    resp, err = parse_response(raw, NodeKind.REASONING, ReasoningTask.DEPARTMENT)
    assert err is None
    outs, problems = to_outputs(resp, _reasoning_ctx(), inputs)
    assert [o.output_type for o in outs] == [TypeName.CASE_SUMMARY, TypeName.DEPARTMENT_SUGGESTION]
    assert problems == ["o-x-summary cites ids that were not among its inputs: ['it-vitals']",
                        "o-x-department cites ids that were not among its inputs: ['it-vitals']"]


def test_model_can_abstain_and_bad_json_is_reported():
    resp, err = parse_response('{"status":"abstain","reason":"no complaint stated","missing_data":["chief complaint"]}',
                               NodeKind.REASONING, ReasoningTask.CARE)
    assert isinstance(resp, AbstainResponse) and err is None
    outs, problems = to_outputs(resp, _reasoning_ctx(ReasoningTask.CARE), list(demo_t1_outputs().values())[:2])
    assert outs[0].output_type is TypeName.ABSTENTION and problems == []
    assert parse_response('{"status":"ok","summary":"s"}', NodeKind.REASONING, ReasoningTask.CARE)[0] is None


def test_uncited_suggestion_is_a_problem_not_a_crash():
    resp = parse_response('{"status":"ok","summary":"s","department":"d","rationale":"r"}',
                          NodeKind.REASONING, ReasoningTask.DEPARTMENT)[0]
    outs, problems = to_outputs(resp, _reasoning_ctx(), [demo_t1_outputs()["read_text"]])
    assert outs == [] and "must cite" in problems[0]


def test_rule_abstention_runs_before_the_model():
    out = demo_t1_outputs()
    assert rule_abstention(_reasoning_ctx(), [out["read_text"], out["read_vitals"]]) is None
    a = rule_abstention(_reasoning_ctx(), [out["read_text"]])
    assert a.missing_data == ["vital signs (Vitals)"]


def test_reader_response_records_what_was_read():
    items = {i.item_id: i for i in journey_items()}
    resp = parse_response('{"summary":"dyspnea","cites":["it-intake"]}', NodeKind.READER_TEXT)[0]
    ctx = RunContext(graph_id="g", node_id="read_text", kind=NodeKind.READER_TEXT, produced_at=T2_TIME, id_prefix="o")
    outs, problems = to_outputs(resp, ctx, [items["it-intake"], items["it-t1-confirm"]])
    assert problems == [] and set(outs[0].read_types) == {TypeName.CLINICAL_TEXT, TypeName.CONFIRMED_RESULT}


def test_guided_decoding_schema_uses_any_of():
    schema = response_schema(NodeKind.REASONING, ReasoningTask.CARE)
    assert "anyOf" in schema and "oneOf" not in schema and "discriminator" not in schema


def test_external_model_cannot_receive_local_data():
    """R72 at compile time: local_only data must not reach an external Provider, even via upstream nodes."""
    graph, snap = demo_t1_graph()
    items = [i.model_copy(update={"data_policy": DataPolicy.LOCAL_ONLY}) if i.item_id == "it-intake" else i
             for i in snap.items]
    snap = Snapshot(patient_id=snap.patient_id, encounter_id=snap.encounter_id,
                    assessment_time=snap.assessment_time, items=items)
    ext = ProviderRef(kind=ProviderKind.EXTERNAL_MODEL, name="external:x")
    nodes = [n.model_copy(update={"provider": ext}) if n.node_id == "reasoning" else n for n in graph.nodes]
    g = graph.model_copy(update={"nodes": nodes, "snapshot_hash": snap.content_hash()})
    assert "reasoning: external provider would receive local_only data" in check_graph(g, snap)


def test_unsupported_numbers_flags_invented_values():
    from medx_contracts.model_io import unsupported_numbers

    items = {i.item_id: i for i in journey_items()}
    resp = parse_response('{"summary":"SpO2 91%, HR 108, temp 39.5","cites":["it-vitals"]}', NodeKind.READER_VITALS_LABS)[0]
    assert unsupported_numbers(resp, [items["it-vitals"]]) == ["39.5"]


def test_gateway_refuses_local_data_for_external_provider():
    from medx_contracts.model_io import gateway_refusal

    items = {i.item_id: i for i in journey_items()}
    local = items["it-intake"].model_copy(update={"data_policy": DataPolicy.LOCAL_ONLY})
    assert gateway_refusal(ProviderKind.EXTERNAL_MODEL, [local, items["it-vitals"]]).endswith(
        "['it-intake'] cannot go to an external provider"
    )
    assert gateway_refusal(ProviderKind.OWN_MODEL, [local]) is None
    assert gateway_refusal(ProviderKind.EXTERNAL_MODEL, [items["it-vitals"]]) is None


def test_contract_1_1_0_additions():
    """1.1.0 adds file download and documents the SSE id / Last-Event-ID details. Nothing is removed."""
    pytest.importorskip("fastapi")
    from medx_contracts.api import build_app
    from medx_contracts.common import CONTRACT_VERSION

    assert CONTRACT_VERSION == "1.15.0"
    spec = build_app().openapi()
    assert spec["info"]["version"] == CONTRACT_VERSION
    download = spec["paths"]["/patients/{patient_id}/files/{sha256}"]["get"]
    assert {"200", "304", "404"} <= set(download["responses"])
    assert list(download["responses"]["200"]["content"]) == ["application/octet-stream"]
    sha = next(p for p in download["parameters"] if p["name"] == "sha256")
    assert sha["schema"]["pattern"] == "^[0-9a-f]{64}$"
    upload = spec["paths"]["/patients/{patient_id}/files"]["post"]["responses"]
    assert {"201", "413", "415"} <= set(upload)
    assert {"401", "429"} <= set(spec["paths"]["/auth/login"]["post"]["responses"])
    assert "502" in download["responses"]
    regenerate = spec["paths"]["/graphs/{graph_id}/regenerate"]["post"]["responses"]
    assert "501" not in regenerate and {"201", "422"} <= set(regenerate)  # 1.1.1: the built route
    decision = spec["paths"]["/checkpoints/{checkpoint_id}/decision"]["post"]["responses"]["409"]["description"]
    assert all(code in decision for code in ("already_decided", "not_waiting", "id_conflict"))
    events = spec["paths"]["/events"]["get"]
    names = {p["name"]: p["in"] for p in events["parameters"]}
    assert names == {"patient_id": "query", "workflow": "query", "Last-Event-ID": "header"}


def test_new_order_replacement_is_additive_and_keeps_old_serialization():
    from medx_contracts.data import MedicationList
    from medx_contracts.examples import journey_items

    order = next(item for item in journey_items() if item.item_id == "it-new-orders")
    old_payload = order.model_dump(mode="json")
    assert "supersedes_item_id" not in old_payload
    assert MedicationList.model_validate(old_payload).model_dump(mode="json") == old_payload
    new_payload = {**old_payload, "supersedes_item_id": "earlier-order"}
    assert MedicationList.model_validate(new_payload).model_dump(mode="json") == new_payload
    with pytest.raises(ValidationError, match="cannot replace itself"):
        MedicationList.model_validate({**new_payload, "supersedes_item_id": order.item_id})
    with pytest.raises(ValidationError, match="only a new-order list"):
        MedicationList.model_validate({**new_payload, "list_kind": "prior"})


@pytest.mark.parametrize(("status", "allergens"), [
    ("present", []), ("present", [" "]), ("unknown", ["amoxicillin"]), ("confirmed_none", ["amoxicillin"]),
])
def test_structured_allergy_history_rejects_contradictory_entries(status, allergens):
    with pytest.raises(ValidationError, match="present history requires named allergens"):
        TypeAdapter(NewDataItem).validate_python({
            "data_type": "AllergyHistory", "patient_id": "p", "item_id": "h", "available_at": T3_TIME,
            "source": {"kind": "staff_entry"}, "data_policy": "local_only", "status": status, "allergens": allergens,
        })


def test_allergy_reaction_and_severity_are_optional_per_allergen():
    base_body = {
        "data_type": "AllergyHistory", "patient_id": "p", "item_id": "h", "available_at": T3_TIME,
        "source": {"kind": "staff_entry"}, "data_policy": "local_only", "status": "present",
    }
    # Old payloads without the new field still validate and round-trip unchanged.
    old = TypeAdapter(NewDataItem).validate_python(base_body | {"allergens": ["penicillin"]})
    assert old.allergy_details == []
    assert "allergy_details" not in old.model_dump(mode="json", exclude_defaults=True)
    # Left out of the plain dump too, so AllergyHistory items saved before 1.14.0 keep their hashes.
    assert "allergy_details" not in old.model_dump(mode="json")

    body = base_body | {"allergens": ["penicillin", "sulfa"], "allergy_details": [
        {"allergen": "penicillin", "reaction": "anaphylaxis", "severity": "life_threatening"},
        {"allergen": "sulfa", "reaction": "rash"},
    ]}
    item = TypeAdapter(NewDataItem).validate_python(body)
    assert item.allergy_details[0].severity.value == "life_threatening"
    assert item.allergy_details[1].severity is None
    assert TypeAdapter(NewDataItem).validate_python(item.model_dump(mode="json")) == item

    for bad in ({"allergen": "penicillin", "severity": "fatal"},
                {"allergen": "penicillin", "reaction": ""},
                {"allergen": "aspirin", "reaction": "rash"},
                {"allergen": "penicillin", "reaction": "rash"} | {"unknown": 1}):
        with pytest.raises(ValidationError):
            TypeAdapter(NewDataItem).validate_python(base_body | {"allergens": ["penicillin"], "allergy_details": [bad]})
    with pytest.raises(ValidationError, match="each allergen once"):
        TypeAdapter(NewDataItem).validate_python(base_body | {"allergens": ["penicillin"], "allergy_details": [
            {"allergen": "penicillin", "reaction": "rash"}, {"allergen": "penicillin", "reaction": "hives"}]})


def test_home_medication_review_keeps_expectation_explicit():
    body = {
        "data_type": "HomeMedicationReview", "patient_id": "p", "item_id": "h", "available_at": T3_TIME,
        "source": {"kind": "staff_entry"}, "data_policy": "local_only",
        "entries": [{"medication": {"name": "Medicine A"}, "current_use": "taking"}],
    }
    assert TypeAdapter(NewDataItem).validate_python(body).entries[0].expected_order is False
    entry = body["entries"][0] | {"expected_order": True, "current_use": "unsure"}
    with pytest.raises(ValidationError, match="confirmed as taking"):
        TypeAdapter(NewDataItem).validate_python(body | {"entries": [entry]})


def test_contract_1_6_0_red_flag_accepts_clinical_text():
    """1.6.0: Red-flag reads the patient's own words (symptom rules), still from rules Providers only."""
    from medx_contracts.nodes import NODE_LIBRARY

    spec = NODE_LIBRARY[NodeKind.RED_FLAG]
    assert TypeName.CLINICAL_TEXT in accepts(NodeKind.RED_FLAG, ProviderKind.RULES)
    assert {TypeName.FINDINGS, TypeName.VITALS} <= spec.accepts
    assert spec.providers == frozenset({ProviderKind.RULES}) and spec.mandatory
    for graph, snap in (demo_t1_graph(), demo_t2_graph(), demo_t3_graph()):
        assert graph.node("red_flag").input_item_ids == ["it-vitals", "it-intake"]
        assert check_graph(graph, snap) == []


def test_managed_workflow_command_and_voice_contract():
    from pydantic import TypeAdapter, ValidationError

    from medx_contracts.workflow import (
        EncounterVoiceRequest,
        EncounterWorkflow,
        HoldPrescription,
        ReferToDepartment,
        WorkflowCommand,
    )

    commands = TypeAdapter(WorkflowCommand)
    body = {
        "kind": "hold_prescription",
        "command_id": "cmd-1",
        "work_item_id": "work-1",
        "expected_revision": 2,
        "order_item_id": "order-1",
        "reason": "Needs prescriber review",
    }
    assert isinstance(commands.validate_python(body), HoldPrescription)
    referral = {
        "kind": "refer_to_department", "command_id": "cmd-2", "work_item_id": "work-2",
        "expected_revision": 1, "department": "cardiology",
    }
    assert isinstance(commands.validate_python(referral), ReferToDepartment)
    assert set(commands.json_schema()["discriminator"]["mapping"]) == {
        "complete_no_medication", "refer_to_department", "hold_prescription", "record_pharmacy_review", "retry_stage",
        "call_patient", "hand_over",
    }
    with pytest.raises(ValidationError):
        commands.validate_python({**body, "reason": " "})
    with pytest.raises(ValidationError):
        commands.validate_python({**body, "expected_revision": 0})
    with pytest.raises(ValidationError):
        commands.validate_python({**body, "kind": "retry_stage"})
    assert EncounterVoiceRequest().model_dump(mode="json") == {"mode": "cascade", "language": "th"}
    with pytest.raises(ValidationError):
        EncounterVoiceRequest(mode="realtime", language="en")
    workflow = EncounterWorkflow.model_validate({
        "encounter": {
            "encounter_id": "encounter-1",
            "patient_id": "patient-1",
            "opened_by": "nurse-1",
            "opened_at": "2026-11-28T10:00:00Z",
            "revision": 1,
        },
        "work_items": [],
        "actions": [],
    })
    assert workflow.active_order_ids == workflow.reviews == workflow.available_commands == []


def test_dispense_commands_are_optional_additions():
    from pydantic import TypeAdapter, ValidationError

    from medx_contracts.api import build_app
    from medx_contracts.workflow import (
        DISPENSE_CHECKLIST,
        CallPatient,
        EncounterActionView,
        HandOver,
        WorkflowCommand,
        WorkKind,
    )

    assert WorkKind.DISPENSE == "dispense"
    assert [check.value for check in DISPENSE_CHECKLIST] == [
        "right_patient", "right_medicine", "right_strength_dose", "right_quantity", "label_directions",
        "counselling_allergies",
    ]
    commands = TypeAdapter(WorkflowCommand)
    common = {"command_id": "c-1", "work_item_id": "w-1", "expected_revision": 1}
    assert isinstance(commands.validate_python({**common, "kind": "call_patient"}), CallPatient)
    handover = {**common, "kind": "hand_over", "checklist": [c.value for c in DISPENSE_CHECKLIST],
                "received_by": "relative", "receiver_name": "Synthetic Relative"}
    assert isinstance(commands.validate_python(handover), HandOver)
    for bad in ({"received_by": "neighbour"}, {"checklist": ["made_up"]}, {"checklist": None}):
        with pytest.raises(ValidationError):
            commands.validate_python({**handover, **bad})
    # Earlier clients still parse: the three new action fields are optional.
    action = {"action_id": "a-1", "encounter_id": "e-1", "kind": "patient_called", "actor_id": "u-1",
              "created_at": "2026-12-09T10:00:00Z"}
    view = EncounterActionView.model_validate(action)
    assert (view.received_by, view.receiver_name, view.checklist) == (None, None, [])
    schemas = build_app().openapi()["components"]["schemas"]
    assert {"CallPatient", "HandOver", "DispenseCheck", "Recipient"} <= set(schemas)
    assert not {"received_by", "receiver_name", "checklist"} & set(schemas["EncounterActionView"].get("required", []))


def test_contract_1_10_0_lists_staff():
    from medx_contracts.api import build_app

    operation = build_app().openapi()["paths"]["/staff"]["get"]
    schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
    assert schema == {"type": "array", "items": {"$ref": "#/components/schemas/User"}, "title": "Response List Staff Staff Get"}


def test_contract_1_11_0_lists_past_work():
    from medx_contracts.api import build_app

    params = {p["name"]: p for p in build_app().openapi()["paths"]["/work-items"]["get"]["parameters"]}
    assert set(params) == {"role", "encounter_id", "status", "updated_since", "limit"}
    assert not any(p["required"] for p in params.values())
    status = params["status"]["schema"]["anyOf"][0]
    assert status == {"type": "array", "items": {"$ref": "#/components/schemas/WorkStatus"}}
    assert params["limit"]["schema"]["anyOf"][0] == {"type": "integer", "maximum": 500, "minimum": 1}


def test_contract_1_12_0_keeps_old_vitals_and_alerts_hashes():
    """Fields added in 1.12.0 stay out of the JSON when absent, so items and outputs from before keep their hashes."""
    from medx_contracts.outputs import Alerts

    old_vitals_keys = {
        "item_id", "patient_id", "encounter_id", "data_type", "event_time", "available_at", "source", "data_policy",
        "heart_rate", "sbp", "dbp", "resp_rate", "temp_c", "spo2", "pain_score", "weight_kg", "height_cm",
    }
    assert set(vitals().model_dump(mode="json")) == old_vitals_keys
    assert set(items_adapter.dump_python([vitals()], mode="json")[0]) == old_vitals_keys
    on_air = vitals(supplemental_oxygen=False, consciousness="alert").model_dump(mode="json")
    assert (on_air["supplemental_oxygen"], on_air["consciousness"]) == (False, "alert")
    assert Vitals(item_id="v2", patient_id="p1", available_at=NOW, source=Source(kind=SourceKind.SYNTHETIC),
                  consciousness="new_confusion").consciousness == "new_confusion"

    alerts = Alerts(output_id="o1", graph_id="g1", node_id="red_flag", produced_at=NOW,
                    data_policy="external_allowed", rule_set_version="synthetic-0.4")
    assert "early_warning" not in alerts.model_dump(mode="json")
    assert "early_warning" not in output_adapter.dump_python(alerts, mode="json")


def _news2_parts(**points):
    from medx_contracts.outputs import News2Parameter

    return [{"parameter": p.value, "value": None if points.get(p.value) is None else "x", "points": points.get(p.value)}
            for p in News2Parameter]


def test_contract_1_12_0_early_warning_score_is_checked():
    from medx_contracts.outputs import EarlyWarningScore

    every = {"resp_rate": 3, "spo2": 0, "supplemental_oxygen": 2, "sbp": 0, "heart_rate": 1, "consciousness": 0, "temp_c": 1}
    full = EarlyWarningScore(score=7, complete=True, vitals_item_id="v1", parameters=_news2_parts(**every))
    assert (full.scale, full.score) == ("NEWS2", 7)
    partial = EarlyWarningScore(score=3, complete=False, vitals_item_id="v1", parameters=_news2_parts(resp_rate=3))
    assert partial.parameters[1].points is None
    for bad in (
        {"score": 6, "complete": True, "parameters": _news2_parts(**every)},            # wrong sum
        {"score": 3, "complete": True, "parameters": _news2_parts(resp_rate=3)},        # not complete
        {"score": 7, "complete": True, "parameters": list(reversed(_news2_parts(**every)))},  # order
        {"score": 0, "complete": False, "parameters": [{"parameter": "spo2", "value": "95", "points": None}] * 7},
    ):
        with pytest.raises(ValidationError):
            EarlyWarningScore(vitals_item_id="v1", **bad)


def test_contract_1_12_0_encounter_diagnosis():
    from medx_contracts import EncounterDiagnosis

    base = {"item_id": "d1", "patient_id": "p1", "encounter_id": "e-1", "available_at": NOW,
            "source": {"kind": "staff_entry"}, "data_policy": "local_only"}
    entries = [{"text": "Acute upper respiratory infection", "icd10": "J06.9", "primary": True},
               {"text": "Hypertension", "primary": False}]
    item = EncounterDiagnosis(**base, diagnoses=entries)
    assert "icd10" not in item.model_dump(mode="json")["diagnoses"][1]
    [parsed] = items_adapter.validate_python([item.model_dump(mode="json")])
    assert isinstance(parsed, EncounterDiagnosis)
    assert TypeAdapter(NewDataItem).validate_python(item.model_dump(mode="json")) == item
    for bad in (
        {**base, "diagnoses": [{**entries[0], "primary": False}]},                     # no primary
        {**base, "diagnoses": [entries[0], {**entries[1], "primary": True}]},          # two primaries
        {**base, "diagnoses": []},
        {**base, "encounter_id": None, "diagnoses": entries},
        {**base, "source": {"kind": "synthetic"}, "diagnoses": entries},
        {**base, "diagnoses": [{"text": "x", "icd10": "j06", "primary": True}]},
    ):
        with pytest.raises(ValidationError):
            EncounterDiagnosis(**bad)


def test_contract_1_13_0_asr_corrections_are_optional_and_keep_old_hashes():
    """IntakeFields.asr_corrections stays out of the JSON when empty, so intake items from before keep their hashes."""
    from medx_contracts.data import AsrCorrection, IntakeFields

    assert set(IntakeFields().model_dump(mode="json")) == {
        "chief_complaint", "onset", "symptoms", "allergies", "medications", "past_history", "missing_fields"}
    fixed = IntakeFields(asr_corrections=[AsrCorrection(turn=2, heard="med foreman", term="metformin")])
    assert fixed.model_dump(mode="json")["asr_corrections"] == [{"turn": 2, "heard": "med foreman", "term": "metformin"}]
    with pytest.raises(ValidationError):
        AsrCorrection(turn=0, heard="x", term="metformin")


def test_contract_1_15_0_name_limits_and_stored_text_still_loads():
    """Bad names fail validation; a stored empty or long text still loads (the backend checks new texts only)."""
    from medx_contracts import ClinicalText
    from medx_contracts.api import PatientCreate

    item = {"item_id": "t", "patient_id": "p", "source": {"kind": "staff_entry"}, "data_policy": "local_only",
            "available_at": "2026-12-01T00:00:00Z", "kind": "clinical_note"}
    for stored in ("", "x" * 20001):
        assert ClinicalText(**item, text=stored).text == stored
    assert PatientCreate(display_name="  Somchai  ").display_name == "Somchai"
    assert PatientCreate(display_name="n" * 200)
    for bad in ("", "   ", "n" * 201):
        with pytest.raises(ValidationError):
            PatientCreate(display_name=bad)


def test_draft_allergy_check_request_needs_rows():
    from medx_contracts.api import DraftAllergyCheckRequest
    with pytest.raises(ValidationError):
        DraftAllergyCheckRequest(allergens=["amoxicillin"], rows=[])
    req = DraftAllergyCheckRequest(rows=[{"row_id": "r1", "medication": {"name": "Amoxicillin"}}])
    assert req.allergens == []
