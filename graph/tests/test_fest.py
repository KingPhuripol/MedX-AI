"""Regression tests for the MedRec TMT/FEST matching and pair semantics."""

import json

from medx_contracts.common import MedicationEntry
from medx_contracts.medication_screening import FestInteraction, FestScreeningRow

from medx_graph.nodes.fest import FestIndex, ProductMapping, screen_medications
from medx_graph.nodes.ingredient_routes import IngredientRoutes
from medx_graph.nodes.tmt import Catalogue

RELEASE = "TMTRF20261116"


def catalogue():
    products = [
        {
            "tpu": tpu, "gpu": tpu, "label": f"{brand} {strength} ({form})", "trade_name": brand,
            "generic_name": generic, "form": form, "strength": strength, "coverage": "complete",
            "substances": [(tpu, generic)],
        }
        for tpu, brand, strength, form, generic in (
            ("111", "Synthetic A", "5 mg", "tablet", "test ingredient a"),
            ("112", "Synthetic A", "5 mg/5 mL", "solution", "test ingredient a"),
            ("211", "Synthetic B", "81 mg", "film-coated tablet", "test ingredient b"),
        )
    ]
    return Catalogue(json.dumps({"schema": 1, "release": RELEASE, "products": products}).encode())


def row(tpu, label, *, release=RELEASE):
    return FestScreeningRow(row_id=tpu, medication=MedicationEntry(
        name=label, code=tpu, code_system="tmt", tmt_release=release,
    ))


def rule(key):
    return FestInteraction(rule_id=key, relevance="Forholdsregler bør tas", consequence=None,
                           condition="Only under the recorded source condition.", mechanism=None,
                           source_basis=None, updated=None, references=[], matched_atcs=([], []))


def test_search_and_selection_use_printed_strength_and_form():
    cat = catalogue()
    assert [p.tpu for p in cat.search("Synthetic A ๕ มก.", form="เม็ด")] == ["111"]
    assert [p.tpu for p in cat.search("Synthetic A 5mg/5mL")] == ["112"]
    selected = row("111", "Synthetic A")
    assert cat.selected(selected.medication) is not None
    assert cat.selected(selected.medication.model_copy(update={"label_strength": "5 mg/5 mL"})) is None
    assert cat.selected(selected.medication.model_copy(update={"dosage_form": "solution"})) is None


def test_opposing_class_rule_survives_explicit_fest_coverage_gap():
    cat = catalogue()
    index = FestIndex(
        release="fixture", sha256="source-sha", mapping_version="fixture", mapping_sha256="mapping-sha",
        fingerprint="fixture",
        products={
            "111": ProductMapping("complete", "mapped", "53", "53", {"a": "test ingredient a"}, frozenset({"B01AA03"})),
            "211": ProductMapping("complete", "mapped", "53", "53", {"b": "test ingredient b"}, frozenset({"N02BA01"})),
        },
        rules={"opposing": rule("opposing"), "same-side": rule("same-side")},
        memberships={"B01": [("opposing", 2), ("same-side", 1)],
                     "N02BA01": [("opposing", 1), ("same-side", 1)]},
        unassessed=frozenset({"B01AA03"}),
        routes=IngredientRoutes("fixture", {}, {}, {}, {}, {}),
    )
    a, b = row("111", "Synthetic A"), row("211", "Synthetic B")
    (pair,) = screen_medications(cat, [a, b], index).pairs
    assert pair.status == "partial"
    (match,) = pair.interactions
    assert match.rule_id == "opposing" and match.matched_atcs == (["B01"], ["N02BA01"])
    wrong_release = row("211", "Synthetic B", release="TMTRF20251116")
    (pair,) = screen_medications(cat, [a, wrong_release], index).pairs
    assert pair.status == "unassessed" and not pair.interactions


def test_oral_fallback_keeps_alternative_classification_evidence():
    cat = catalogue()
    index = FestIndex(
        release="fixture", sha256="source-sha", mapping_version="fixture", mapping_sha256="mapping-sha",
        fingerprint="fixture",
        products={
            "111": ProductMapping(
                "complete", "no_exact_fest_product_form_route", "53", "53", {"a": "test ingredient a"}, frozenset(),
            ),
            "211": ProductMapping("complete", "mapped", "53", "53", {"b": "test ingredient b"}, frozenset({"N02BA01"})),
        },
        rules={"opposing": rule("opposing")},
        memberships={"B01": [("opposing", 2)], "N02BA01": [("opposing", 1)]},
        unassessed=frozenset(),
        routes=IngredientRoutes(
            "fixture", {"test ingredient a": {"53": {"B01AA03": {"53": "1"}, "A01AA01": {"53": "2"}}}}, {}, {}, {}, {},
        ),
    )
    report = screen_medications(cat, [row("111", "Synthetic A"), row("211", "Synthetic B")], index)
    (pair,) = report.pairs
    assert pair.status == "partial" and report.ingredient_mapping_version == "fixture"
    (match,) = pair.interactions
    fallback = match.ingredient_route_match
    assert fallback.references and fallback.classification_support.total == 2
    assert fallback.classification_support.matches == [("B01AA03", None)]
