"""Possible allergy conflicts by drug class (WHO ATC group from FEST), with synthetic reference data."""

import asyncio
import json

import pytest
from medx_contracts.common import CodeSystem, MedicationEntry
from medx_contracts.graph import GraphNode, ProviderRef
from medx_contracts.model_io import RunContext
from medx_contracts.nodes import NodeKind, ProviderKind
from medx_contracts.outputs import MedicationIssues, MedicationIssueType
from test_handlers_t2_t3 import AT, intake, order
from test_tmt_reconciliation import history, product

from medx_graph.nodes import pharma
from medx_graph.nodes.allergy_classes import named_class
from medx_graph.nodes.fest import FestIndex, ProductMapping
from medx_graph.nodes.ingredient_routes import IngredientRoutes
from medx_graph.nodes.tmt import Catalogue

RELEASE = "TMTRF20261116"
AMOX, AMP, CEF, PARA, UNCLASSED = ("11", "amoxicillin"), ("12", "ampicillin"), ("13", "cefalexin"), \
    ("14", "paracetamol"), ("15", "test ingredient")
ALLERGY = MedicationIssueType.ALLERGY_CONFLICT


@pytest.fixture
def catalogue():
    products = [
        product("401", "501", "Amox Synth (amoxicillin 500 mg) capsule", "Amox Synth", [AMOX]),
        product("402", "502", "Ampi Synth (ampicillin 500 mg) capsule", "Ampi Synth", [AMP]),
        product("403", "503", "Cefa Synth (cefalexin 500 mg) capsule", "Cefa Synth", [CEF]),
        product("404", "504", "Para Synth (paracetamol 500 mg) tablet", "Para Synth", [PARA]),
        product("405", "505", "Unclassed Synth", "Unclassed Synth", [UNCLASSED]),
    ]
    return Catalogue(json.dumps({"schema": 1, "release": RELEASE, "products": products}).encode())


@pytest.fixture
def fest():
    def oral(atc):
        return {"53": {atc: {"53": f"ID_{atc}"}}}

    routes = IngredientRoutes(
        "fixture",
        {"amoxicillin": oral("J01CA04"), "ampicillin": {"43": {"J01CA01": {"810": "ID_AMP"}}},
         "cefalexin": oral("J01DB01"), "paracetamol": oral("N02BE01")},
        {}, {"amoxicillin trihydrate": {"target": "amoxicillin", "precise_id": "p", "parent_id": "q"}}, {}, {},
    )
    mapped = ProductMapping("complete", "mapped", "53", "53", dict([AMOX]), frozenset({"J01CA04"}))
    return FestIndex("fixture", "sha", "fixture", "mapping-sha", "fingerprint", {"401": mapped}, {}, {},
                     frozenset(), routes)


def tmt(name, code):
    return MedicationEntry(name=name, code=code, code_system=CodeSystem.TMT, tmt_release=RELEASE)


def found(issues):
    return [(i.rule_id, [d.name for d in i.drugs]) for i in issues
            if i.issue_type is ALLERGY or i.rule_id == "pharma.tmt.allergy_not_checked"]


@pytest.mark.parametrize("text, label", [
    ("Penicillin", "penicillins"), ("penicillins", "penicillins"), ("Penicillin class (rash)", "penicillins"),
    ("PCN", "penicillins"), ("เพนิซิลลิน", "penicillins"), ("Cephalosporins", "cephalosporins"),
    ("sulfa drugs", "sulfonamide antibacterials"), ("Beta-lactam antibiotics", "beta-lactam antibacterials"),
    ("NSAIDs", "NSAIDs"), ("ยากลุ่มเอ็นเสด", "NSAIDs"), ("Opioid allergy", "opioids"), ("ACEI", "ACE inhibitors"),
    ("Aromatic AEDs", "aromatic anticonvulsants"), ("Tetracycline class", "tetracyclines"),
    ("ยากลุ่มเตตราไซคลิน", "tetracyclines"), ("กลุ่มเพนิซิลลิน", "penicillins"), ("ซัลฟา", "sulfonamide antibacterials"),
    ("tetracycline", None), ("ibuprofen", None),
    ("penicillamine", None), ("amoxicillin", None), ("", None),
])
def test_allergy_names_that_mean_a_class(text, label):
    cls = named_class(text)
    assert (cls.label if cls else None) == label


def test_penicillin_allergy_flags_amoxicillin_from_tmt_and_free_text(catalogue, fest):
    staff = history("present", "Penicillin")
    selected, typed = tmt("Amox Synth", "401"), MedicationEntry(name="Amoxicillin", dose_value=500, dose_unit="mg")
    issues, cites = pharma.reconcile([order(selected, typed, tmt("Para Synth", "404")), staff, intake()],
                                     catalogue, fest)
    assert found(issues) == [("pharma.tmt.allergy_class", ["Amox Synth"]),
                             ("pharma.tmt.allergy_class", ["Amoxicillin"])]
    first = next(i for i in issues if i.rule_id == "pharma.tmt.allergy_class")
    assert first.conflicting_sources == ["it-order", staff.item_id] and staff.item_id in cites
    assert "possible allergy conflict" in first.explanation and "J01CA04" in first.explanation


def test_unresolved_free_text_is_matched_by_class_member_name(catalogue, fest):
    typed = MedicationEntry(name="Amoxicillin 500mg cap")
    issues, _ = pharma.reconcile([order(typed), history("present", "penicillin"), intake()], catalogue, fest)
    # The identity stays unchecked; the possible conflict is added beside it, never instead of it.
    assert [i.rule_id for i in issues] == ["pharma.tmt.identity_not_checked", "pharma.tmt.allergy_class.name"]
    assert issues[1].issue_type is ALLERGY and "amoxicillin" in issues[1].explanation


def test_orders_with_no_class_stay_unchecked(catalogue, fest):
    issues, _ = pharma.reconcile([order(tmt("Unclassed Synth", "405"), MedicationEntry(name="Zorbitrex"),
                                        tmt("Para Synth", "404")), history("present", "penicillin"), intake()],
                                 catalogue, fest)
    unchecked, = [i for i in issues if i.rule_id == "pharma.tmt.allergy_not_checked"]
    assert [d.name for d in unchecked.drugs] == ["Unclassed Synth", "Zorbitrex"]
    assert unchecked.issue_type is MedicationIssueType.NOT_CHECKED and "J01C" in unchecked.explanation
    assert not [i for i in issues if i.issue_type is ALLERGY]


def test_drug_allergy_suggests_its_class_but_not_a_neighbouring_class(catalogue, fest):
    orders = order(tmt("Amox Synth", "401"), tmt("Ampi Synth", "402"), tmt("Cefa Synth", "403"))
    issues, _ = pharma.reconcile([orders, history("present", "amoxicillin"), intake()], catalogue, fest)
    assert found(issues) == [("pharma.tmt.allergy_overlap", ["Amox Synth"]),
                             ("pharma.tmt.allergy_class", ["Ampi Synth"])]
    ampicillin, = [i for i in issues if i.rule_id == "pharma.tmt.allergy_class"]
    assert "J01CA01" in ampicillin.explanation and "'amoxicillin' (J01CA04)" in ampicillin.explanation


def test_beta_lactam_allergy_covers_cephalosporins(catalogue, fest):
    orders = order(tmt("Amox Synth", "401"), tmt("Cefa Synth", "403"), tmt("Para Synth", "404"))
    issues, _ = pharma.reconcile([orders, history("present", "beta-lactam"), intake()], catalogue, fest)
    assert found(issues) == [("pharma.tmt.allergy_class", ["Amox Synth"]),
                             ("pharma.tmt.allergy_class", ["Cefa Synth"])]


def test_intake_allergy_with_reaction_is_matched_by_class(catalogue, fest):
    reported = intake(allergies=["Penicillin (rash)"])
    issues, _ = pharma.reconcile([order(MedicationEntry(name="Amoxicillin")), reported], catalogue, fest)
    conflict, = issues
    assert conflict.rule_id == "pharma.tmt.allergy_class" and conflict.conflicting_sources[-1] == reported.output_id
    assert "'penicillin'" in conflict.explanation


def test_without_fest_a_class_allergy_stays_unchecked(catalogue):
    issues, _ = pharma.reconcile([order(tmt("Amox Synth", "401")), history("present", "penicillin"), intake()],
                                 catalogue)
    unchecked, = issues
    assert unchecked.rule_id == "pharma.tmt.allergy_not_checked"
    assert "FEST drug classes are unavailable" in unchecked.explanation


def test_handler_passes_fest_to_the_class_check(catalogue, fest):
    version = pharma.rules_version(catalogue, fest)
    provider = ProviderRef(kind=ProviderKind.RULES, name=pharma.PROVIDER_NAME, model_version=version)
    node = GraphNode(node_id="pharma", kind=NodeKind.PHARMA_AGENT, provider=provider, input_item_ids=["x"])
    ctx = RunContext(graph_id="g", node_id="pharma", kind=NodeKind.PHARMA_AGENT, produced_at=AT, id_prefix="o-g-pharma")
    inputs = [order(tmt("Amox Synth", "401")), history("present", "penicillin"), intake()]
    result = asyncio.run(pharma.run_pharma(node, ctx, inputs, catalogue=catalogue, fest=fest))
    out, = result.outputs
    assert isinstance(out, MedicationIssues) and version.startswith("logic-9+")
    assert [i.rule_id for i in out.issues] == ["pharma.tmt.allergy_class"]


# ---------------------------------------------------------------- classes beyond the beta-lactams

WIDE = {  # synthetic ingredient -> WHO ATC codes, as the FEST ingredient index gives them
    "ibuprofen": ["M01AE01", "M02AA13"], "celecoxib": ["M01AH01"], "acetylsalicylic acid": ["B01AC06", "N02BA01"],
    "morphine": ["N02AA01"], "codeine": ["R05DA04"], "tramadol": ["N02AX02"],
    "enalapril": ["C09AA02"], "losartan": ["C09CA01"],
    "ciprofloxacin": ["J01MA02", "S01AE03"], "levofloxacin": ["J01MA12"],
    "azithromycin": ["J01FA10"], "clarithromycin": ["J01FA09"],
    "doxycycline": ["J01AA02"], "tetracycline": ["J01AA07"],
    "gentamicin": ["J01GB03"], "amikacin": ["J01GB06"], "streptomycin": ["J01GA01"],
    "carbamazepine": ["N03AF01"], "phenytoin": ["N03AB02"], "levetiracetam": ["N03AX14"],
}
# TMT substance names that differ from the FEST ingredient name (a synonym and a salt).
TMT_NAMES = {"acetylsalicylic acid": "aspirin", "enalapril": "enalapril maleate"}


@pytest.fixture
def wide():
    names = [TMT_NAMES.get(name, name) for name in WIDE]
    products = [product(str(600 + i), str(700 + i), f"{name} 10 mg tablet (synthetic)", f"Synth {name}",
                        [(str(800 + i), name)]) for i, name in enumerate(names)]
    catalogue = Catalogue(json.dumps({"schema": 1, "release": RELEASE, "products": products}).encode())
    routes = IngredientRoutes(
        "wide", {name: {"53": {atc: {"53": f"ID_{atc}"} for atc in atcs}} for name, atcs in WIDE.items()}, {},
        {"enalapril maleate": {"target": "enalapril", "precise_id": "p", "parent_id": "q"}},
        {"aspirin": {"target": "acetylsalicylic acid", "unii": "R16CO5Y76E"}}, {},
    )
    fest = FestIndex("fixture", "sha", "fixture", "mapping-sha", "fingerprint", {}, {}, {}, frozenset(), routes)
    return catalogue, fest


@pytest.mark.parametrize("allergy, ordered, flagged", [
    # NSAIDs as a class include coxibs and aspirin; one NSAID or aspirin suggests only the non-selective ones.
    ("NSAIDs", ["ibuprofen", "celecoxib", "aspirin", "losartan"], ["ibuprofen", "celecoxib", "aspirin"]),
    ("ยากลุ่มเอ็นเสด", ["ibuprofen"], ["ibuprofen"]),
    ("ibuprofen", ["aspirin", "celecoxib"], ["aspirin"]),
    ("aspirin", ["ibuprofen", "celecoxib"], ["ibuprofen"]),
    # Opioids as a class; one phenanthrene suggests only the phenanthrenes.
    ("Opioids", ["morphine", "tramadol", "codeine"], ["morphine", "tramadol", "codeine"]),
    ("codeine", ["morphine", "tramadol"], ["morphine"]),
    ("tramadol", ["morphine"], []),
    # ACE inhibitors, never angiotensin II receptor blockers.
    ("ACE inhibitor", ["enalapril maleate", "losartan"], ["enalapril maleate"]),
    ("enalapril maleate", ["losartan"], []),
    ("Fluoroquinolones", ["ciprofloxacin", "azithromycin"], ["ciprofloxacin"]),
    ("ciprofloxacin", ["levofloxacin"], ["levofloxacin"]),
    ("Macrolides", ["clarithromycin"], ["clarithromycin"]),
    ("azithromycin", ["clarithromycin"], []),
    ("tetracycline class", ["doxycycline"], ["doxycycline"]),
    ("doxycycline", ["tetracycline"], ["tetracycline"]),
    ("aminoglycosides", ["streptomycin", "amikacin"], ["streptomycin", "amikacin"]),
    ("gentamicin", ["amikacin", "streptomycin"], ["amikacin"]),
    ("Aromatic anticonvulsants", ["carbamazepine", "levetiracetam"], ["carbamazepine"]),
    ("carbamazepine", ["phenytoin", "levetiracetam"], ["phenytoin"]),
])
def test_wider_allergy_classes(wide, allergy, ordered, flagged):
    catalogue, fest = wide
    orders = order(*(MedicationEntry(name=name) for name in ordered))
    issues, _ = pharma.reconcile([orders, history("present", allergy), intake()], catalogue, fest)
    assert found(issues) == [("pharma.tmt.allergy_class", [name]) for name in flagged]
    assert all("possible allergy conflict" in i.explanation for i in issues if i.issue_type is ALLERGY)


def test_nsaid_allergy_flags_free_text_ibuprofen_by_name(wide):
    catalogue, fest = wide
    typed = MedicationEntry(name="Ibuprofen 400mg tab")
    issues, _ = pharma.reconcile([order(typed), history("present", "NSAID"), intake()], catalogue, fest)
    assert [i.rule_id for i in issues] == ["pharma.tmt.identity_not_checked", "pharma.tmt.allergy_class.name"]
    assert "ibuprofen, one of the NSAIDs (WHO ATC M01AE01)" in issues[1].explanation



def test_draft_allergy_issues_match_what_pharmacy_would_see(catalogue, fest):
    from medx_contracts.medication_screening import FestScreeningRow
    rows = [FestScreeningRow(row_id=f"row-{i}", medication=tmt(name, code)) for i, (name, code) in
            enumerate([("Amox Synth", "401"), ("Ampi Synth", "402"), ("Para Synth", "404")])]
    issues = pharma.draft_allergy_issues(catalogue, fest, ["amoxicillin", " ", "Amoxicillin"], rows)
    assert found(issues) == [("pharma.tmt.allergy_overlap", ["Amox Synth"]),
                             ("pharma.tmt.allergy_class", ["Ampi Synth"])]
    assert issues[0].conflicting_sources == ["row-0", "allergy"]
    assert pharma.draft_allergy_issues(catalogue, fest, [], rows) == []
    assert found(pharma.draft_allergy_issues(catalogue, fest, ["Penicillin"], rows)) == [
        ("pharma.tmt.allergy_class", ["Amox Synth"]), ("pharma.tmt.allergy_class", ["Ampi Synth"])]
