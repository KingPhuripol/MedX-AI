"""Coverage and provenance for exact DDInter ingredient screening."""

import json
from dataclasses import replace

from test_fest import catalogue, row

from medx_graph.nodes.ddinter import DDInterIndex
from medx_graph.nodes.fest import screen_medications
from medx_graph.nodes.pharma import rules_version


def index():
    return DDInterIndex(json.dumps({
        "schema": 1, "release": "demo release", "source_sha256": {"category.csv": "fixture"},
        "drugs": {"DDInter1": "Test Ingredient A", "DDInter2": "Test Ingredient B",
                  "DDInter3": "Ambiguous", "DDInter4": "ambiguous", "DDInter5": "Other",
                  "DDInter6": "Warfarin", "DDInter7": "Sodium chloride", "DDInter8": "Salty",
                  "DDInter9": "Salty sodium", "DDInter10": "Dup", "DDInter11": "dup"},
        "pairs": [["DDInter1", "DDInter2", "Major"]],
    }).encode())


def test_ddinter_preserves_original_severity_and_order_even_without_fest():
    cat, ddi = catalogue(), index()
    rows = [row("211", "Synthetic B"), row("111", "Synthetic A")]
    report = screen_medications(cat, rows, None, ddi)
    (pair,) = report.pairs
    assert (pair.fest_status, pair.ddinter.status, pair.status) == ("unassessed", "potential", "partial")
    (hit,) = pair.ddinter.interactions
    assert hit.drug_ids == ("DDInter2", "DDInter1") and hit.severity == "Major"
    assert pair.ddinter.source == "DDInter 2.0 public CSV" and not pair.interactions
    assert report.ddinter_release == "demo release" and report.ddinter_sha256 == ddi.sha256
    assert rules_version(cat, None, ddi) != rules_version(cat)
    assert screen_medications(cat, rows, None).pairs[0].ddinter is None


def test_exact_only_partial_combination_ambiguity_and_absent_pairs():
    cat, ddi = catalogue(), index()
    a = cat.selected(row("111", "Synthetic A").medication)
    b = cat.selected(row("211", "Synthetic B").medication)
    combo = replace(a, substances=(*a.substances, ("13", "Ambiguous"), ("14", "Unlisted hydrochloride")))
    hit = ddi.screen(ddi.coverage(combo), ddi.coverage(b))
    assert hit.status == "partial" and len(hit.interactions) == 1
    assert hit.unmapped_substances == (["Ambiguous", "Unlisted hydrochloride"], [])
    other = replace(b, substances=(("15", "Other"),))
    assert ddi.screen(ddi.coverage(a), ddi.coverage(other)).status == "lookup_complete"
    assert ddi.screen(ddi.coverage(a), ddi.coverage(a)).status == "unassessed"
    assert ddi.screen(ddi.coverage(a), ddi.coverage(None)).status == "unassessed"
    stale = row("211", "Synthetic B", release="TMTRF20251116")
    report = screen_medications(cat, [row("111", "Synthetic A"), stale], None, ddi)
    assert report.pairs[0].ddinter.status == "unassessed"


def test_both_sources_can_flag_the_same_pair_with_their_own_severity():
    from test_fest import rule

    from medx_graph.nodes.fest import FestIndex, ProductMapping
    from medx_graph.nodes.ingredient_routes import IngredientRoutes

    cat, ddi = catalogue(), index()
    fest = FestIndex(
        "fixture", "source", "mapping", "mapping-sha", "fingerprint",
        {
            "111": ProductMapping("complete", "mapped", None, None, {}, frozenset({"B01AA03"})),
            "211": ProductMapping("complete", "mapped", None, None, {}, frozenset({"N02BA01"})),
        },
        {"r": rule("r")}, {"B01": [("r", 1)], "N02": [("r", 2)]},
        frozenset(), IngredientRoutes("fixture", {}, {}, {}, {}, {}),
    )
    pair, = screen_medications(cat, [row("111", "Synthetic A"), row("211", "Synthetic B")], fest, ddi).pairs
    assert pair.status == pair.fest_status == pair.ddinter.status == "potential"
    assert pair.interactions[0].relevance == "Forholdsregler bør tas"
    assert pair.ddinter.interactions[0].severity == "Major"


def test_salt_words_are_stripped_only_when_the_exact_name_has_no_match():
    ddi, cat = index(), catalogue()
    sel = cat.selected(row("111", "Synthetic A").medication)

    def covered(*names):
        cov = ddi.coverage(replace(sel, substances=tuple((str(i), n) for i, n in enumerate(names))))
        return cov.ids, cov.unmapped

    assert covered("Warfarin Sodium") == ({"DDInter6"}, [])  # salt maps to base
    assert covered("warfarin sodium monohydrate") == ({"DDInter6"}, [])  # several trailing words
    assert covered("Dup hydrochloride") == (set(), ["Dup hydrochloride"])  # ambiguous base stays unmapped
    assert covered("Salty sodium") == ({"DDInter9"}, [])  # exact match wins over stripping to "salty"
    assert covered("Salty sodium monohydrate") == ({"DDInter9"}, [])  # one word at a time: "salty sodium" first
    assert covered("Sodium chloride") == ({"DDInter7"}, [])  # exact salt-only name still matches
    assert covered("Sodium") == (set(), ["Sodium"])  # never strips the last word
