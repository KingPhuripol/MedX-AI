"""T2 and T3 node handlers: Reader: CXR through a fake specialist, CT/MRI unsupported, the labs path,
and the rules Pharma Agent with its synthetic dictionary. Synthetic data only; no network, no DB."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from conftest import EXT_TEXT, SYN, FakeModel, cxr, identity, items_t1, lab, profile_with, setup_graph, snap
from medx_contracts import examples as ex
from medx_contracts.api import RegenerateRequest
from medx_contracts.common import DataPolicy, FileRef, ImageFormat, MedicationEntry, TypeName
from medx_contracts.data import CTVolume, LabResult, LabSeries, MedicationList, MedicationListKind, MRIVolume
from medx_contracts.graph import GraphNode, GraphStatus, NodeStatus, ProviderRef
from medx_contracts.model_io import ReaderResponse, RunContext, to_outputs
from medx_contracts.nodes import NodeKind, ProviderKind
from medx_contracts.outputs import (
    CareSuggestion,
    Finding,
    Findings,
    MedicationIssues,
    MedicationIssueType,
    check_output,
    read_types_of,
)
from medx_contracts.snapshot import build_snapshot

from medx_graph import (
    CompileError,
    ExecutorConfig,
    FailureKind,
    ModelResult,
    NodeFailure,
    Stage,
    compile_regeneration,
    default_registry,
    demo_profile,
    execute,
    t2_registry,
)
from medx_graph.nodes import pharma, pharma_rules
from medx_graph.nodes import vitals as vitals_reader
from medx_graph.nodes.image import CT_MRI_DEFERRED, OWN_IMAGE_DEFERRED, CXRReaderHandler
from medx_graph.profiles import OWN_DEV, SPECIALIST_CXR, profile_from_providers

S = NodeStatus
AT = ex.T0 + timedelta(minutes=140)


class SpecialistModel(FakeModel):
    """FakeModel that answers Reader: CXR like the specialist adapter (ReaderResponse, no cites) and
    Reader: Text with scripted allergies and medications. Records the Provider and inputs of each call."""

    def __init__(self, allergies: list[str] | None = None, medications: list[MedicationEntry] | None = None) -> None:
        super().__init__()
        self.allergies = allergies or []
        self.medications = medications or []
        self.seen: dict[str, tuple[ProviderRef, list]] = {}

    async def run_node(self, provider, ctx, inputs, *, max_calls=2, call_id_sink=None):
        self.seen[ctx.node_id] = (provider, list(inputs))
        if ctx.kind is NodeKind.READER_CXR:
            self.calls.append(ctx.node_id)
            reply = ReaderResponse(summary="Synthetic CXR reading.", findings=[
                Finding(label="right lower lobe consolidation", evidence=[inputs[0].item_id])])
            outputs, problems = to_outputs(reply, ctx, inputs)
            assert not problems, problems
            return ModelResult(outputs=outputs, call_ids=[f"spec-{len(self.calls)}"])
        if ctx.kind is NodeKind.READER_TEXT and (self.allergies or self.medications):
            reply = ReaderResponse(cites=[inputs[0].item_id], summary="Synthetic intake reading.",
                                   allergies=self.allergies, medications=self.medications)
            outputs, problems = to_outputs(reply, ctx, inputs)
            assert not problems, problems
            return ModelResult(outputs=outputs, call_ids=["text-1"])
        return await super().run_node(provider, ctx, inputs, max_calls=max_calls, call_id_sink=call_id_sink)


def run(store, model, graph_id="g1"):
    return asyncio.run(execute(graph_id, store, default_registry(model), config=ExecutorConfig(node_deadline_s=5)))


def all_outputs(store, graph_id="g1") -> list:
    graph, _ = store.graphs[graph_id]
    return [o for n in graph.nodes for o in store.outputs_of(graph_id, n.node_id)]


def assert_cites_and_policy(outputs: list) -> None:
    assert outputs
    for o in outputs:
        assert o.cites, f"{o.output_id} has no cites"
        assert o.data_policy in (DataPolicy.EXTERNAL_ALLOWED, DataPolicy.LOCAL_ONLY)


def ct(item_id="it-ct", minutes=75) -> CTVolume:
    return CTVolume(item_id=item_id, patient_id=ex.PATIENT, encounter_id=ex.ENCOUNTER,
                    available_at=ex.T0 + timedelta(minutes=minutes), source=SYN,
                    file=FileRef(uri=f"s3://test/{item_id}.nii.gz", sha256="2" * 64), format=ImageFormat.NIFTI)


# ---------------------------------------------------------------- T2: Reader: CXR


def test_t2_cxr_runs_through_the_specialist_to_reasoning_and_the_doctor(store):
    setup_graph(store, snap([*items_t1(), cxr("it-cxr-a")], ex.T2_TIME), Stage.T2)  # no lab: the CXR is the test
    model = SpecialistModel()
    assert run(store, model) is GraphStatus.WAITING_CONFIRMATION

    node = "read_cxr_it-cxr-a"
    provider, inputs = model.seen[node]
    assert provider == SPECIALIST_CXR and [i.item_id for i in inputs] == ["it-cxr-a"]
    assert store.run("g1", node).status is S.DONE and store.run("g1", node).gateway_call_ids[0].startswith("spec-")
    (read,) = store.outputs_of("g1", node)
    assert isinstance(read, Findings) and read.read_types == [TypeName.CXR_IMAGE]
    assert read.cites == ["it-cxr-a"]  # the specialist sent none; a one-image Reader cites its image

    _, reasoning_inputs = model.seen["reasoning"]
    assert read in reasoning_inputs and TypeName.CXR_IMAGE in read_types_of(reasoning_inputs)
    care = [o for o in store.outputs_of("g1", "reasoning") if isinstance(o, CareSuggestion)]
    assert care and read.output_id in care[0].cites  # not an Abstention: the CXR satisfied "a test result"
    assert store.run("g1", "doctor_check").status is S.WAITING_CONFIRMATION
    assert_cites_and_policy(all_outputs(store))


def _cxr_node(provider=SPECIALIST_CXR) -> tuple[GraphNode, RunContext]:
    node = GraphNode(node_id="read_cxr_x", kind=NodeKind.READER_CXR, provider=provider, input_item_ids=["it-x"])
    return node, RunContext(graph_id="g", node_id=node.node_id, kind=NodeKind.READER_CXR, produced_at=AT,
                            id_prefix="o-g-read_cxr_x")


def test_cxr_reader_rejects_read_types_that_do_not_match_the_image():
    image = cxr("it-x")

    class Lying:
        async def run_node(self, provider, ctx, inputs, *, max_calls=2, call_id_sink=None):
            out = Findings(output_id=f"{ctx.id_prefix}-findings", graph_id=ctx.graph_id, node_id=ctx.node_id,
                           produced_at=ctx.produced_at, data_policy=DataPolicy.EXTERNAL_ALLOWED, cites=["it-x"],
                           read_types=[TypeName.CXR_IMAGE, TypeName.LAB_SERIES], summary="x")
            return ModelResult(outputs=[out], call_ids=["c1"])

    node, ctx = _cxr_node()
    res = asyncio.run(CXRReaderHandler(Lying())(node, ctx, [image]))
    assert isinstance(res, NodeFailure) and res.kind is FailureKind.INVALID_OUTPUT
    assert "read_types" in res.message and res.call_ids == ["c1"]


def test_cxr_reader_rejects_an_empty_reading_or_evidence_for_another_item():
    """graph-review 18 Nov P2: an empty reply is not a test result; evidence must be the input image."""
    image = cxr("it-x")

    def reader(**kw):
        class Reply:
            async def run_node(self, provider, ctx, inputs, *, max_calls=2, call_id_sink=None):
                out = Findings(output_id=f"{ctx.id_prefix}-findings", graph_id=ctx.graph_id, node_id=ctx.node_id,
                               produced_at=ctx.produced_at, data_policy=DataPolicy.EXTERNAL_ALLOWED,
                               read_types=[TypeName.CXR_IMAGE], **kw)
                return ModelResult(outputs=[out], call_ids=["c1"])
        return CXRReaderHandler(Reply())

    node, ctx = _cxr_node()
    for kw, problem in (({"summary": "  "}, "empty reading"),
                        ({"summary": "x", "findings": [Finding(label="effusion", evidence=["it-other"])]},
                         "other items"),
                        ({"summary": "x", "cites": ["it-other"]}, "other items")):
        res = asyncio.run(reader(**kw)(node, ctx, [image]))
        assert isinstance(res, NodeFailure) and res.kind is FailureKind.INVALID_OUTPUT and problem in res.message
    ok = asyncio.run(reader(summary="Image unreadable: rotated film.")(node, ctx, [image]))
    assert not isinstance(ok, NodeFailure) and ok.outputs[0].cites == ["it-x"]


def test_cxr_reader_needs_exactly_one_image():
    node, ctx = _cxr_node()
    handler = CXRReaderHandler(SpecialistModel())
    for inputs in ([], [cxr("it-a"), cxr("it-b")], [cxr("it-a"), lab()]):
        res = asyncio.run(handler(node, ctx, inputs))
        assert isinstance(res, NodeFailure) and res.kind is FailureKind.INVALID_INPUT


def test_own_model_cxr_reader_is_unsupported_with_a_reason():
    node, ctx = _cxr_node(OWN_DEV)
    res = asyncio.run(t2_registry(SpecialistModel()).run(node, ctx, [cxr("it-x")]))
    assert isinstance(res, NodeFailure) and res.kind is FailureKind.UNSUPPORTED and res.message == OWN_IMAGE_DEFERRED


@pytest.mark.parametrize("provider", [OWN_DEV, EXT_TEXT])
@pytest.mark.parametrize("volume_type", [CTVolume, MRIVolume])
def test_volume_is_unsupported_and_the_graph_still_reaches_the_doctor(store, provider, volume_type):
    volume = volume_type.model_validate(ct().model_dump(exclude_unset=True))
    graph = setup_graph(store, snap([*items_t1(), lab(), volume], ex.T2_TIME), Stage.T2,
                        profile_with(reasoning__care=provider))
    ct_node = next(n.node_id for n in graph.nodes if n.kind is NodeKind.READER_CT_MRI)
    model = SpecialistModel()
    assert run(store, model) is GraphStatus.WAITING_CONFIRMATION
    assert ct_node not in model.calls  # never sent to a model
    run_ = store.run("g1", ct_node)
    assert run_.status is S.FAILED and run_.error == f"unsupported: {CT_MRI_DEFERRED}"
    assert store.run("g1", "reasoning").status is S.DONE  # the lab still counts as a test result
    assert model.seen["reasoning"][0] == provider
    assert any(isinstance(out, CareSuggestion) for out in store.outputs_of("g1", "reasoning"))
    assert store.run("g1", "doctor_check").status is S.WAITING_CONFIRMATION


# ---------------------------------------------------------------- T2: labs only


def test_t2_lab_only_reaches_care_reasoning(store):
    setup_graph(store, snap([*items_t1(), lab(value=2.0)], ex.T2_TIME), Stage.T2)
    model = SpecialistModel()
    assert run(store, model) is GraphStatus.WAITING_CONFIRMATION
    (labs,) = store.outputs_of("g1", "read_labs")
    assert labs.read_types == [TypeName.LAB_SERIES] and labs.cites == ["it-lab2"]
    assert [f.label for f in labs.findings] == ["high Creatinine"]
    _, reasoning_inputs = model.seen["reasoning"]
    assert labs in reasoning_inputs and TypeName.LAB_SERIES in read_types_of(reasoning_inputs)
    assert any(isinstance(o, CareSuggestion) for o in store.outputs_of("g1", "reasoning"))
    assert store.run("g1", "doctor_check").status is S.WAITING_CONFIRMATION
    assert_cites_and_policy(all_outputs(store))


def test_labs_without_their_own_range_use_the_synthetic_table():
    at = ex.T0 + timedelta(minutes=60)

    def result(name, value, unit, **kw):
        return LabResult(name=name, value=value, unit=unit, reported_at=at, **kw)

    item = LabSeries(item_id="it-lab3", patient_id=ex.PATIENT, encounter_id=ex.ENCOUNTER, available_at=at,
                     source=SYN, results=[
                         result("Potassium", 6.1, "mmol/L"),                     # table: high
                         result("Sodium", 140, "mmol/L"),                        # table: normal
                         result("Potassium", 6.1, "mEq/dL"),                     # unit not in the table
                         result("Ferritin", 900, "ng/mL"),                       # name not in the table
                         result("Potassium", 6.1, "mmol/L", ref_low=3.0, ref_high=6.5),  # own range wins
                         result("WBC", 15, "10^3/µL"),                            # µL spelling: table, high
                     ])
    findings, summary, checked = vitals_reader.lab_findings(item)
    assert [(f.label, f.detail) for f in findings] == [
        ("high Potassium", f"6.1 mmol/L (synthetic reference 3.5-5, {vitals_reader.LAB_RANGES_VERSION})"),
        ("high WBC", f"15 10^3/µL (synthetic reference 4-11, {vitals_reader.LAB_RANGES_VERSION})")]
    assert checked == 4 and "Ferritin 900 ng/mL (not checked)" in summary
    assert "Potassium 6.1 mEq/dL (not checked)" in summary
    assert vitals_reader.RULES_VERSION == demo_profile().provider(NodeKind.READER_VITALS_LABS).model_version


# ---------------------------------------------------------------- T3: Pharma Agent rules


def meds(item_id: str, kind: MedicationListKind, *entries: MedicationEntry, **kw) -> MedicationList:
    return MedicationList(item_id=item_id, patient_id=ex.PATIENT, encounter_id=ex.ENCOUNTER, available_at=AT,
                          source=SYN, list_kind=kind, entries=list(entries), **kw)


def med(name: str, dose: float | None = None, unit: str | None = "mg", **kw) -> MedicationEntry:
    return MedicationEntry(name=name, dose_value=dose, dose_unit=unit if dose is not None else None, **kw)


def intake(allergies=(), medications=(), output_id="o-g-read_text-findings") -> Findings:
    return Findings(output_id=output_id, graph_id="g", node_id="read_text", produced_at=AT,
                    data_policy=DataPolicy.EXTERNAL_ALLOWED, cites=["it-intake"], read_types=[TypeName.CLINICAL_TEXT],
                    summary="Synthetic intake.", allergies=list(allergies), medications=list(medications))


def order(*entries: MedicationEntry) -> MedicationList:
    return meds("it-order", MedicationListKind.NEW_ORDER, *entries, ordered_by="dr-test")


def prior(*entries: MedicationEntry) -> MedicationList:
    return meds("it-prior", MedicationListKind.PRIOR, *entries)


def run_pharma(inputs: list, provider: ProviderRef | None = None):
    node = GraphNode(node_id="pharma", kind=NodeKind.PHARMA_AGENT,
                     provider=provider or demo_profile().provider(NodeKind.PHARMA_AGENT), input_item_ids=["x"])
    ctx = RunContext(graph_id="g", node_id="pharma", kind=NodeKind.PHARMA_AGENT, produced_at=AT, id_prefix="o-g-pharma")
    res = asyncio.run(pharma.run_pharma(node, ctx, inputs))
    if isinstance(res, NodeFailure):
        return res
    (out,) = res.outputs
    assert isinstance(out, MedicationIssues) and check_output(out, inputs) == []
    assert out.cites == [getattr(x, "item_id", None) or x.output_id for x in inputs]
    known = set(out.cites)
    for issue in out.issues:
        assert issue.conflicting_sources and set(issue.conflicting_sources) <= known, issue
        assert issue.explanation
    return out


def rules(out: MedicationIssues, *, intake_missing: bool = False) -> list[tuple[str, MedicationIssueType, list[str]]]:
    """The issues; `pharma.intake_missing` (no intake Findings in the inputs) only if asked for."""
    return [(i.rule_id, i.issue_type, i.conflicting_sources) for i in out.issues
            if intake_missing or i.rule_id != "pharma.intake_missing"]


def test_duplicate_therapy_by_class_and_by_ingredient():
    out = run_pharma([order(med("Ibuprofen", 400), med("Amoxicillin", 500), med("Augmentin", 1, "g")),
                      prior(med("Naproxen", 250))])
    assert rules(out) == [
        ("pharma.duplicate.same_class", MedicationIssueType.DUPLICATE_THERAPY, ["it-order", "it-prior"]),
        ("pharma.duplicate.same_ingredient", MedicationIssueType.DUPLICATE_THERAPY, ["it-order"]),
    ]
    assert [d.name for d in out.issues[0].drugs] == ["Ibuprofen", "Naproxen"]
    assert [d.name for d in out.issues[1].drugs] == ["Amoxicillin", "Augmentin"]


def test_allergy_conflict_from_intake_findings():
    findings = intake(allergies=["Penicillin allergy"])
    findings.findings.append(Finding(label="แพ้ยา NSAIDs", evidence=["it-intake"]))
    out = run_pharma([order(med("Amoxicillin/Clavulanate", 1, "g"), med("Aspirin", 81), med("Paracetamol", 500)),
                      findings])
    assert rules(out) == [
        ("pharma.allergy_conflict", MedicationIssueType.ALLERGY_CONFLICT, ["it-order", findings.output_id]),
        ("pharma.allergy_conflict", MedicationIssueType.ALLERGY_CONFLICT, ["it-order", findings.output_id]),
    ]
    assert [i.drugs[0].name for i in out.issues] == ["Amoxicillin/Clavulanate", "Aspirin"]
    assert "'penicillin'" in out.issues[0].explanation and "'nsaid'" in out.issues[1].explanation


def test_no_interaction_checks_per_design_c10():
    """DESIGN.md C10: drug-drug interactions are out of scope, so warfarin + ibuprofen gives no issue."""
    out = run_pharma([order(med("Warfarin", 5)), prior(med("Ibuprofen", 400)), intake()])
    assert out.issues == []


def test_clean_order_has_no_issues_but_is_still_an_output():
    reported = meds("it-reported", MedicationListKind.PATIENT_REPORTED, med("Metformin", 500))
    out = run_pharma([order(med("Paracetamol", 500), med("Amlodipine", 5)),
                      prior(med("Amlodipine", 5), med("Metformin", 500)), reported, intake()])
    assert out.issues == []  # amlodipine 5 mg on both lists is a continuation, not a duplicate
    assert out.cites == ["it-order", "it-prior", "it-reported", "o-g-read_text-findings"]


def test_unknown_drug_is_flagged_never_silently_passed():
    out = run_pharma([order(med("Zorbitrex", 10)), intake(medications=[MedicationEntry(name="ยาความดัน")])])
    assert rules(out) == [
        ("pharma.not_in_dictionary", pharma.ISSUE_TYPE_NOT_IN_DICTIONARY, ["it-order"]),
        ("pharma.not_in_dictionary.compared", pharma.ISSUE_TYPE_NOT_IN_DICTIONARY, ["o-g-read_text-findings"]),
    ]
    assert "not in the synthetic drug dictionary" in out.issues[0].explanation


def test_unknown_drug_whose_name_holds_an_allergy_term():
    out = run_pharma([order(med("Penicillin V", 500)), intake(allergies=["penicillin"])])
    assert [r for r, _, _ in rules(out)] == ["pharma.not_in_dictionary", "pharma.allergy_conflict.name"]


def test_dose_rules():
    out = run_pharma([order(med("Amlodipine", 20), med("Metformin", 1, "tab"), med("Simvastatin", 40)),
                      prior(med("Simvastatin", 20))])
    assert [(r, t) for r, t, _ in rules(out)] == [
        ("pharma.dose_out_of_range", MedicationIssueType.DOSE_MISMATCH),
        ("pharma.dose_unchecked", MedicationIssueType.NOT_CHECKED),
        ("pharma.dose_differs_from_list", MedicationIssueType.DOSE_MISMATCH),
    ]
    assert out.issues[2].conflicting_sources == ["it-order", "it-prior"]


def test_two_orders_are_compared_with_each_other():
    """graph-review 18 Nov P1: a duplicate split over two new-order lists of one encounter."""
    second = meds("it-order-2", MedicationListKind.NEW_ORDER, med("Naproxen", 250), ordered_by="dr-test")
    out = run_pharma([order(med("Ibuprofen", 400)), second, intake()])
    assert rules(out) == [("pharma.duplicate.same_class", MedicationIssueType.DUPLICATE_THERAPY,
                           ["it-order", "it-order-2"])]


def test_allergy_with_reaction_text_and_combination_names():
    """graph-review 18 Nov P1: "amoxicillin (rash)" and Augmentin with generic name amoxicillin."""
    assert pharma.allergy_terms("Amoxicillin (rash)") == ["amoxicillin"]
    assert pharma.allergy_terms("penicillin: hives") == ["penicillin"]
    assert pharma.allergy_terms("amoxicillin rash") == ["amoxicillin"]
    assert pharma.allergy_terms("แพ้ยา penicillin และ sulfa") == ["penicillin", "sulfonamide"]
    findings = intake(allergies=["Amoxicillin (rash)"])
    out = run_pharma([order(med("Amoxicillin", 500)), findings])
    assert [r for r, _, _ in rules(out)] == ["pharma.allergy_conflict"]

    augmentin = MedicationEntry(name="Augmentin", generic_name="amoxicillin", dose_value=1, dose_unit="g")
    assert pharma.resolve(augmentin).key == "amoxicillin/clavulanate"
    out = run_pharma([order(augmentin), intake(allergies=["clavulanate"])])
    assert [r for r, _, _ in rules(out)] == ["pharma.allergy_conflict"]


def test_unclear_identity_and_unmapped_allergy_are_reported():
    odd = MedicationEntry(name="Lipitor", generic_name="simvastatin", dose_value=20, dose_unit="mg")
    out = run_pharma([order(odd), intake(allergies=["shellfish"])])
    assert [r for r, _, _ in rules(out)] == ["pharma.identity_unclear", "pharma.allergy_not_in_dictionary"]
    assert "shellfish" in out.issues[1].explanation


def test_missing_intake_is_reported_not_a_clean_check():
    """graph-review 18 Nov P1: with no intake Findings (no intake, or Reader: Text failed), the
    allergy check had no source; that is an issue, not an empty result."""
    out = run_pharma([order(med("Paracetamol", 500))])
    assert rules(out, intake_missing=True) == [
        ("pharma.intake_missing", pharma.ISSUE_TYPE_UNCHECKED, ["it-order"])]
    empty = run_pharma([order()])  # an empty order list: nothing to check
    assert empty.issues == []


def test_each_conflicting_dose_is_its_own_issue_and_unconvertible_doses_are_reported():
    """graph-review 18 Nov P2."""
    reported = meds("it-reported", MedicationListKind.PATIENT_REPORTED, med("Simvastatin", 10))
    out = run_pharma([order(med("Simvastatin", 40)), prior(med("Simvastatin", 20)), reported, intake()])
    assert rules(out) == [
        ("pharma.dose_differs_from_list", MedicationIssueType.DOSE_MISMATCH, ["it-order", "it-prior"]),
        ("pharma.dose_differs_from_list", MedicationIssueType.DOSE_MISMATCH, ["it-order", "it-reported"]),
    ]
    assert "20 mg" in out.issues[0].explanation and "10 mg" in out.issues[1].explanation
    out = run_pharma([order(med("Amlodipine", 5)), prior(med("Amlodipine", 1, "tab")), intake()])
    assert [r for r, _, _ in rules(out)] == ["pharma.dose_not_compared"]


def test_the_same_issue_from_two_lists_is_one_issue_citing_both():
    reported = meds("it-reported", MedicationListKind.PATIENT_REPORTED, med("Naproxen", 250))
    out = run_pharma([order(med("Ibuprofen", 400)), prior(med("Naproxen", 250)), reported])
    assert rules(out) == [("pharma.duplicate.same_class", MedicationIssueType.DUPLICATE_THERAPY,
                           ["it-order", "it-prior", "it-reported"])]


def test_pharma_keeps_local_only_and_refuses_other_providers_or_no_orders():
    local = meds("it-prior", MedicationListKind.PRIOR, med("Naproxen", 250), data_policy=DataPolicy.LOCAL_ONLY)
    out = run_pharma([order(med("Ibuprofen", 400)), local])
    assert out.data_policy is DataPolicy.LOCAL_ONLY

    for other in (ProviderRef(kind=ProviderKind.RULES, name=pharma.PROVIDER_NAME, model_version="0.1"),
                  ProviderRef(kind=ProviderKind.RULES, name="rules:other", model_version=pharma.RULES_VERSION)):
        res = run_pharma([order(med("Ibuprofen", 400))], provider=other)
        assert isinstance(res, NodeFailure) and res.kind is FailureKind.UNSUPPORTED
    res = run_pharma([prior(med("Ibuprofen", 400))])
    assert isinstance(res, NodeFailure) and res.kind is FailureKind.INVALID_INPUT


def test_t3_demo_graph_reaches_the_pharmacist_with_every_issue(store):
    snapshot = build_snapshot(ex.journey_items(), ex.PATIENT, ex.T3_TIME, ex.ENCOUNTER)
    graph = setup_graph(store, snapshot, Stage.T3)
    assert graph.node("pharma").provider.model_version == pharma.RULES_VERSION
    assert pharma.RULES_VERSION.endswith(pharma_rules.DICTIONARY_VERSION)
    model = SpecialistModel(allergies=["penicillin"])
    assert run(store, model) is GraphStatus.WAITING_CONFIRMATION

    (issues,) = store.outputs_of("g1", "pharma")
    (text,) = store.outputs_of("g1", "read_text")
    assert rules(issues) == [
        ("pharma.allergy_conflict", MedicationIssueType.ALLERGY_CONFLICT, ["it-new-orders", text.output_id]),
        ("pharma.dose_differs_from_list", MedicationIssueType.DOSE_MISMATCH, ["it-new-orders", "it-home-meds"]),
    ]
    # Every issue goes to the pharmacist: MedicationIssues is wired straight to the checkpoint.
    assert any(e.source == "pharma" and e.target == "pharmacist_check" and e.type is TypeName.MEDICATION_ISSUES
               for e in graph.edges)
    assert store.run("g1", "pharmacist_check").status is S.WAITING_CONFIRMATION
    assert_cites_and_policy(all_outputs(store))


# ---------------------------------------------------------------- dictionary and profiles


def test_the_dictionary_is_small_versioned_labelled_and_consistent():
    assert 15 <= len(pharma_rules.DRUGS) <= 25
    assert (pharma_rules.DICTIONARY_NAME, pharma_rules.DICTIONARY_VERSION) == ("pharma_rules", "synthetic-0.1")
    assert "NOT CLINICALLY VALIDATED" in pharma_rules.__doc__
    assert not hasattr(pharma_rules, "INTERACTIONS")  # FEST uses a separate versioned reference.
    for d in pharma_rules.DRUGS.values():
        assert 0 < d.dose_mg[0] <= d.dose_mg[1]


def test_profile_from_providers_puts_a_specialist_in_the_cxr_slot():
    from test_review_fixes import FakeInfo

    spec = FakeInfo("specialist:cxr", ProviderKind.SPECIALIST_MODEL, "cxr-3", ["reader_cxr"])
    qwen = FakeInfo("qwen-9b", ProviderKind.OWN_MODEL, "rev-7", ["reader_text"], {"prompt_version": "gw-2"})
    profile = profile_from_providers("gw", [qwen, spec], {"reader_text": "qwen-9b"})
    ref = profile.provider(NodeKind.READER_CXR)
    assert (ref.kind, ref.name, ref.model_version) == (ProviderKind.SPECIALIST_MODEL, "specialist:cxr", "cxr-3")
    assert profile.provider(NodeKind.PHARMA_AGENT).model_version == pharma.RULES_VERSION
    with pytest.raises(Exception, match="no Provider"):
        profile_from_providers("gw", [qwen], {"reader_text": "qwen-9b"}).provider(NodeKind.READER_CXR)


def test_profile_from_providers_reads_cxr_with_the_text_provider_when_no_specialist_is_configured():
    """Staging: MedGemma (image_2d) is the only model Provider; specialist:cxr is not configured."""
    from test_review_fixes import FakeInfo

    medgemma = FakeInfo("medgemma", ProviderKind.OWN_MODEL, "e4b-1", ["reader_text", "reader_cxr"])
    # base=demo_profile().defaults is what the backend passes: its placeholder specialist:cxr must not survive.
    profile = profile_from_providers("gw", [medgemma], {"reader_text": "medgemma"}, base=demo_profile().defaults)
    assert profile.provider(NodeKind.READER_CXR).name == "medgemma"
    # A specialist still wins, and a text Provider that takes no images leaves the slot as it was.
    spec = FakeInfo("specialist:cxr", ProviderKind.SPECIALIST_MODEL, "cxr-3", ["reader_cxr"])
    both = profile_from_providers("gw", [medgemma, spec], {"reader_text": "medgemma"})
    assert both.provider(NodeKind.READER_CXR).name == "specialist:cxr"
    text_only = FakeInfo("qwen-9b", ProviderKind.OWN_MODEL, "rev-7", ["reader_text"])
    kept = profile_from_providers("gw", [text_only], {"reader_text": "qwen-9b"}, base=demo_profile().defaults)
    assert kept.provider(NodeKind.READER_CXR) == SPECIALIST_CXR
    # An external_model that takes images is never used: a local_only image would fail the whole compile.
    external = FakeInfo("api-vision", ProviderKind.EXTERNAL_MODEL, "v1", ["reader_text", "reader_cxr"])
    safe = profile_from_providers("gw", [external], {"reader_text": "api-vision"}, base=demo_profile().defaults)
    assert safe.provider(NodeKind.READER_CXR) == SPECIALIST_CXR


@pytest.mark.parametrize("policy", [DataPolicy.EXTERNAL_ALLOWED, DataPolicy.LOCAL_ONLY])
def test_regenerate_ct_with_external_care_respects_volume_policy(store, policy):
    volume = ct().model_copy(update={"data_policy": policy})
    snapshot = snap([lab(), volume], ex.T2_TIME)
    profile = profile_with()
    parent = setup_graph(store, snapshot, Stage.T2, profile)
    request = RegenerateRequest(provider_overrides={"reasoning": EXT_TEXT})
    if policy is DataPolicy.LOCAL_ONLY:
        with pytest.raises(CompileError, match="local_only"):
            compile_regeneration(parent, snapshot, request, profile, identity("child"))
        return
    child = compile_regeneration(parent, snapshot, request, profile, identity("child"))
    store.add_graph(child, snapshot)
    assert run(store, SpecialistModel(), "child") is GraphStatus.WAITING_CONFIRMATION
    assert store.run("child", "read_ct_it-ct").error == f"unsupported: {CT_MRI_DEFERRED}"
    assert store.run("child", "reasoning").status is S.DONE


def test_regenerate_legacy_ct_graph_with_explicit_reader_and_reasoning_swaps(store):
    snapshot = snap([lab(), ct()], ex.T2_TIME)
    legacy = setup_graph(store, snapshot, Stage.T2, profile_with(reader_ct_mri=OWN_DEV))
    profile = profile_with()
    ct_reader = "read_ct_it-ct"
    request = RegenerateRequest(provider_overrides={
        "reasoning": EXT_TEXT, ct_reader: profile.provider(NodeKind.READER_CT_MRI),
    })
    child = compile_regeneration(legacy, snapshot, request, profile, identity("child"))
    assert legacy.node(ct_reader).provider == OWN_DEV
    assert [edge.type for edge in child.edges if edge.source == ct_reader] == [TypeName.FINDINGS]


def test_unsupported_volume_alone_cannot_supply_evidence_for_care(store):
    setup_graph(store, snap([ct()], ex.T2_TIME), Stage.T2, profile_with(reasoning__care=EXT_TEXT))
    model = SpecialistModel()
    assert run(store, model) is GraphStatus.WAITING_CONFIRMATION
    assert not model.calls
    [result] = store.outputs_of("g1", "reasoning")
    assert result.output_type == TypeName.ABSTENTION
