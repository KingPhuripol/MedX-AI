"""MedRec-style TMT reconciliation using a synthetic catalogue."""

import json
from datetime import timedelta

import pytest
from medx_contracts import HomeMedicationReview
from medx_contracts.common import CodeSystem, MedicationEntry
from medx_contracts.medication_screening import MAX_SCREEN_ROWS, FestScreeningRow
from medx_contracts.outputs import MedicationIssueType
from test_handlers_t2_t3 import intake, order, prior

from medx_graph.nodes import pharma
from medx_graph.nodes.fest import FestIndex, ProductMapping, screen_medications
from medx_graph.nodes.ingredient_routes import IngredientRoutes
from medx_graph.nodes.tmt import Catalogue

AMOX = ("101", "amoxicillin")
CLAV = ("102", "clavulanate")
PLACEBO = ("103", "test ingredient")


def product(tpu, gpu, label, trade, substances, coverage="complete"):
    return {
        "tpu": tpu, "gpu": gpu, "label": label, "trade_name": trade,
        "generic_name": " + ".join(name for _, name in substances),
        "strength": "500 mg", "form": "tablet", "coverage": coverage, "substances": substances,
    }


@pytest.fixture
def catalogue():
    products = [
        product("201", "301", "Amox Test A (500 mg tablet)", "Amox Test A", [AMOX]),
        product("202", "301", "Amox Test B (500 mg tablet)", "Amox Test B", [AMOX]),
        product("203", "302", "Augmentin (test)", "Augmentin", [AMOX, CLAV]),
        product("204", "303", "Two Meaning A", "Ambiguous", [AMOX]),
        product("205", "304", "Two Meaning B", "Ambiguous", [PLACEBO]),
        product("206", "305", "No Ingredients", "Unresolved", [], "master_graph_disagreement"),
        product("207", "306", "Amox Test C (250 mg tablet)", "Amox Test C", [AMOX]),
    ]
    return Catalogue(json.dumps({"schema": 1, "release": "TMTRF20261116", "products": products}).encode())


def test_shared_constituents_link_both_sources_and_find_combination_allergy(catalogue):
    first = MedicationEntry(name="Amox Test A", code="201", code_system=CodeSystem.TMT)
    second = MedicationEntry(name="Amox Test B")
    combo = intake(allergies=["Augmentin (rash)"])
    issues, cited = pharma.reconcile([order(first, second), combo], catalogue)
    assert {"it-order", combo.output_id} == set(cited)
    allergies = [issue for issue in issues if issue.issue_type == MedicationIssueType.ALLERGY_CONFLICT]
    assert len(allergies) == 2
    assert all(issue.conflicting_sources == ["it-order", combo.output_id] for issue in allergies)
    shared, = [issue for issue in issues if issue.rule_id == "pharma.tmt.shared_substance"]
    assert shared.drugs == [first, second]
    assert "amoxicillin" in shared.explanation


def test_same_generic_unit_compares_documented_regimens(catalogue):
    first = MedicationEntry(name="Amox Test A", dose_value=250, dose_unit="mg", frequency="วันละ ๒ ครั้ง")
    second = MedicationEntry(name="Amox Test B", dose_value=0.5, dose_unit="g", frequency="daily")
    issues, _ = pharma.reconcile([order(first), prior(second), intake(), history("confirmed_none")], catalogue)
    assert {issue.issue_type for issue in issues} == {
        MedicationIssueType.DOSE_MISMATCH, MedicationIssueType.FREQUENCY_MISMATCH,
    }
    assert all(issue.conflicting_sources == ["it-order", "it-prior"] for issue in issues)


def test_different_strength_generic_unit_skips_regimen_comparison(catalogue):
    first = MedicationEntry(name="Amox Test A", dose_value=500, dose_unit="mg")
    other = MedicationEntry(name="Amox Test C", dose_value=250, dose_unit="mg")
    issues, _ = pharma.reconcile([order(first), prior(other), intake(), history("confirmed_none")], catalogue)
    assert [(issue.rule_id, issue.issue_type) for issue in issues] == [
        ("pharma.tmt.regimen_not_compared", MedicationIssueType.NOT_CHECKED),
    ]


@pytest.mark.parametrize(
    "entry",
    [
        MedicationEntry(name="Ambiguous"),
        MedicationEntry(name="Unresolved"),
        MedicationEntry(name="Amox Test A", code="202", code_system=CodeSystem.TMT),
        MedicationEntry(name="Amox Test A", code="999", code_system=CodeSystem.TMT),
    ],
)
def test_unresolved_identity_is_visible_and_never_guessed(catalogue, entry):
    issues, _ = pharma.reconcile([order(entry), intake(), history("confirmed_none")], catalogue)
    issue, = issues
    assert issue.rule_id == "pharma.tmt.identity_not_checked"
    assert issue.issue_type == MedicationIssueType.NOT_CHECKED
    assert issue.drugs == [entry]


@pytest.mark.parametrize("label", ["Augmentin", "amoxicillin/clavulanate"])
def test_synthetic_fallback_flags_combination_allergy(label):
    entry = MedicationEntry(name="amoxicillin", dose_value=500, dose_unit="mg")
    issues, _ = pharma.reconcile([order(entry), intake(allergies=[label])])
    assert [issue.issue_type for issue in issues] == [MedicationIssueType.ALLERGY_CONFLICT]


def history(status, *terms, item_id="staff-history"):
    from medx_contracts import AllergyHistory

    entry = order()
    return AllergyHistory(item_id=item_id, patient_id=entry.patient_id, available_at=entry.available_at,
                          source={"kind": "staff_entry"}, data_policy="local_only", status=status, allergens=list(terms))


def home_review(*decisions):
    template = order()
    return HomeMedicationReview(
        item_id="review", patient_id=template.patient_id, available_at=template.available_at,
        source={"kind": "staff_entry"}, data_policy="local_only",
        entries=[
            {"medication": medication, "current_use": status, "expected_order": expected}
            for medication, status, expected in decisions
        ],
    )


def test_confirmed_home_ingredients_are_screened_against_orders_only(catalogue):
    def selected(name, code):
        return MedicationEntry(name=name, code=code, code_system="tmt", tmt_release=catalogue.release)

    orders = order(selected("Amox Test A", "201"))
    review = home_review(
        (selected("Amox Test B", "202"), "taking", True),  # same formulation
        (selected("Two Meaning B", "205"), "taking", False),
        (selected("Augmentin", "203"), "taking", False),
        (selected("Two Meaning A", "204"), "stopped", False),
        (selected("Amox Test C", "207"), "on_hold", False),
        (MedicationEntry(name="Unclear"), "unsure", False),
        (selected("Two Meaning B", "205"), "taking", False),  # repeated home formulation
    )
    inputs = [orders, review, intake(), history("confirmed_none")]
    rows, home_ids = pharma._screening_rows(inputs, catalogue)
    report = screen_medications(catalogue, rows, None, home_row_ids=home_ids)
    assert {row.row_id for row in rows} == {"it-order:0", "review:1", "review:2"}
    assert {p.row_ids for p in report.pairs} == {("it-order:0", "review:1"), ("it-order:0", "review:2")}
    issues, cites = pharma.reconcile(inputs, catalogue)
    assert "review" in cites and any(i.rule_id == "pharma.home_use_unsure" for i in issues)
    assert all(i.issue_type is not MedicationIssueType.OMISSION for i in issues)


def test_only_explicitly_expected_absent_medicine_is_an_omission(catalogue):
    home = MedicationEntry(name="Two Meaning B")
    expected = home_review((home, "taking", True))
    unrelated = order(MedicationEntry(name="Amox Test A"))
    issues, _ = pharma.reconcile([unrelated, expected, intake(), history("confirmed_none")], catalogue)
    (issue,) = issues
    assert issue.issue_type is MedicationIssueType.OMISSION
    assert issue.conflicting_sources == ["review", "it-order"]

    unresolved = order(MedicationEntry(name="Ambiguous"))
    issues, _ = pharma.reconcile([unresolved, expected, intake(), history("confirmed_none")], catalogue)
    assert all(i.issue_type is not MedicationIssueType.OMISSION for i in issues)
    assert any(i.rule_id == "pharma.expected_order_not_checked" for i in issues)


def test_overlapping_ingredients_prompt_substitution_review(catalogue):
    expected = home_review((MedicationEntry(name="Amox Test A"), "taking", True))
    combination = order(MedicationEntry(name="Augmentin"))
    issues, _ = pharma.reconcile([combination, expected, intake(), history("confirmed_none")], catalogue)
    assert all(i.issue_type is not MedicationIssueType.OMISSION for i in issues)
    assert any(i.rule_id == "pharma.expected_order_substitution" for i in issues)


def test_later_history_remains_evidence_until_use_is_confirmed(catalogue):
    review = home_review()
    later = prior(MedicationEntry(name="Augmentin")).model_copy(
        update={"available_at": review.available_at + timedelta(minutes=1)},
    )
    new_orders = order(MedicationEntry(name="Amox Test A"))
    inputs = [new_orders, review, later, intake(), history("confirmed_none")]
    issues, _ = pharma.reconcile(inputs, catalogue)
    assert {i.rule_id for i in issues} >= {"pharma.home_review_update", "pharma.tmt.shared_substance"}
    rows, home_ids = pharma._screening_rows(inputs, catalogue)
    assert len(rows) == 1 and not home_ids


def test_home_pair_limit_preserves_screening_for_orders(catalogue):
    selected = MedicationEntry(name="Amox Test A", code="201", code_system="tmt", tmt_release=catalogue.release)
    ordered = [FestScreeningRow(row_id=f"order-{i}", medication=selected) for i in range(2)]
    home = [FestScreeningRow(row_id=f"home-{i}", medication=selected) for i in range(MAX_SCREEN_ROWS)]
    report = screen_medications(catalogue, ordered + home, None, home_row_ids={r.row_id for r in home})
    assert len(report.pairs) == 1 + len(ordered) * len(home)


def test_equivalent_routes_do_not_hide_a_distinct_fest_mapping(catalogue):
    order_drug = MedicationEntry(
        name="Amox Test A", code="201", code_system="tmt", tmt_release=catalogue.release, route="oral",
    )
    home_drug = order_drug.model_copy(update={"name": "Amox Test B", "code": "202", "route": "by mouth"})
    inputs = [order(order_drug), home_review((home_drug, "taking", True))]
    no_fest, _ = pharma._screening_rows(inputs, catalogue)
    assert len(no_fest) == 1
    mapping = ProductMapping("complete", "mapped", "tablet", "53", dict([AMOX]), frozenset({"J01CA04"}))
    fest = FestIndex("fixture", "sha", "fixture", "mapping-sha", "fingerprint", {"202": mapping}, {}, {},
                     frozenset(), IngredientRoutes("fixture", {}, {}, {}, {}, {}))
    with_fest, home_ids = pharma._screening_rows(inputs, catalogue, fest)
    assert len(with_fest) == 2 and home_ids == {"review:0"}

    incompatible = order(order_drug.model_copy(update={"route": "ophthalmic"}))
    issues, _ = pharma.reconcile([incompatible, inputs[1], intake(), history("confirmed_none")], catalogue)
    assert any(i.rule_id == "pharma.expected_order_substitution" for i in issues)


def test_staff_allergy_uses_exact_tmt_ingredient_and_cites_history(catalogue):
    entry = order(MedicationEntry(name="Augmentin"))
    staff = history("present", "amoxicillin", "penicillin class", "amoxicillin derivative")
    issues, cites = pharma.reconcile([entry, staff, intake()], catalogue)
    overlap, *unchecked = issues
    assert overlap.rule_id == "pharma.tmt.allergy_overlap"
    assert overlap.conflicting_sources == [entry.item_id, staff.item_id]
    assert staff.item_id in cites
    assert [i.rule_id for i in unchecked] == ["pharma.tmt.allergy_not_checked"] * 2


def test_unknown_never_clears_prior_or_intake_evidence(catalogue):
    entry = order(MedicationEntry(name="Augmentin"))
    staff = history("present", "amoxicillin")
    unknown = history("unknown", item_id="could-not-confirm")
    reported = intake(allergies=["clavulanate"])
    issues, _ = pharma.reconcile([entry, staff, unknown, reported], catalogue)
    assert [i.rule_id for i in issues].count("pharma.tmt.allergy_overlap") == 2
    assert issues[0].rule_id == "pharma.allergy_history_unknown"
    assert {staff.item_id, unknown.item_id} <= set(issues[0].conflicting_sources)


def test_confirmed_none_surfaces_conflicting_intake_for_review(catalogue):
    entry = order(MedicationEntry(name="Augmentin"))
    staff = history("confirmed_none")
    reported = intake(allergies=["amoxicillin"])
    issues, _ = pharma.reconcile([entry, staff, reported], catalogue)
    issue, overlap = issues
    assert overlap.rule_id == "pharma.tmt.allergy_overlap" and overlap.drugs == entry.entries
    assert issue.rule_id == "pharma.allergy_intake_differs"
    assert {staff.item_id, reported.output_id} <= set(issue.conflicting_sources)


def test_no_history_and_no_intake_terms_never_confirm_none(catalogue):
    issues, _ = pharma.reconcile([order(MedicationEntry(name="Augmentin")), intake()], catalogue)
    assert [i.rule_id for i in issues] == ["pharma.allergy_history_undocumented"]


def test_tmt_does_not_guess_a_longer_intake_term_from_a_known_prefix(catalogue):
    issues, _ = pharma.reconcile([order(MedicationEntry(name="Augmentin")),
                                 intake(allergies=["amoxicillin derivative"])], catalogue)
    assert [i.rule_id for i in issues] == ["pharma.tmt.allergy_not_checked"]


def test_equal_time_disagreement_preserves_positive_evidence(catalogue):
    entry = order(MedicationEntry(name="Augmentin"))
    positive = history("present", "amoxicillin")
    none = history("confirmed_none", item_id="staff-none")
    issues, _ = pharma.reconcile([entry, positive, none, intake()], catalogue)
    discrepancy, overlap = issues
    assert discrepancy.rule_id == "pharma.allergy_histories_disagree"
    assert {positive.item_id, none.item_id} <= set(discrepancy.conflicting_sources)
    assert overlap.rule_id == "pharma.tmt.allergy_overlap"


def test_no_tmt_leaves_staff_class_or_name_for_review():
    entry = order(MedicationEntry(name="amoxicillin", dose_value=500, dose_unit="mg"))
    issues, _ = pharma.reconcile([entry, history("present", "penicillin"), intake()])
    assert [i.rule_id for i in issues] == ["pharma.allergy_tmt_unavailable"]
