"""Type-ahead search over the TMT catalogue: partial words, Thai aliases and ranking."""

import json

from medx_graph.nodes.tmt import Catalogue


def catalogue():
    rows = (
        ("466030", "TYLENOL 500", "paracetamol", "500 mg", "tablet"),
        ("500001", "PARACETAMOL", "paracetamol", "500 mg", "tablet"),
        ("500002", "PARA", "paracetamol", "120 mg/5 mL", "syrup"),
        ("500003", "COLD RELIEF", "chlorphenamine maleate + paracetamol", "2 mg + 325 mg", "tablet"),
        ("500004", "AMLOC", "amlodipine", "5 mg", "tablet"),
    )
    products = [
        {"tpu": tpu, "gpu": None, "label": f"{brand} ({generic} {strength}) {form}", "trade_name": brand,
         "generic_name": generic, "strength": strength, "form": form, "coverage": "incomplete", "substances": []}
        for tpu, brand, generic, strength, form in rows
    ]
    return Catalogue(json.dumps({"schema": 1, "release": "TMTRF20261116", "products": products}).encode())


def tpus(results):
    return [product.tpu for product in results]


def test_partial_last_word_finds_products_while_typing():
    cat = catalogue()
    assert tpus(cat.search("aml")) == ["500004"]
    assert tpus(cat.search("tyl")) == ["466030"]
    assert set(tpus(cat.search("parac"))) == {"466030", "500001", "500002", "500003"}
    assert cat.search("zzz") == []
    # Only the last word may be partial.
    assert cat.search("amlo tablet") == []
    assert tpus(cat.search("amloc tab")) == ["500004"]


def test_ranking_prefers_trade_name_then_single_ingredient_generic():
    cat = catalogue()
    assert tpus(cat.search("para"))[0] == "500002"
    assert tpus(cat.search("paracetamol"))[:1] == ["500001"]
    assert tpus(cat.search("paracetamol"))[-1] == "500003"


def test_thai_aliases_digits_and_units():
    cat = catalogue()
    assert tpus(cat.search("ไทลินอล๕๐๐มก.")) == ["466030"]
    assert tpus(cat.search("ไทลิ")) == ["466030"]
    found = tpus(cat.search("พาราเซตามอล"))
    assert set(found) == {"466030", "500001", "500002", "500003"} and found[-1] == "500003"


def test_strength_and_limit():
    cat = catalogue()
    assert tpus(cat.search("paracetamol 120 mg/5 ml")) == ["500002"]
    assert len(cat.search("paracetamol", limit=2)) == 2
    assert tpus(cat.search("466030")) == ["466030"]
