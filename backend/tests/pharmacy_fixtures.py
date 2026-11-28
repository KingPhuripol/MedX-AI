"""Two fictional TMT products with one interaction in each reference source."""

import gzip
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import NamedTuple

TMT_RELEASE = "TMTRF20000101"
FEST_RELEASE = "fixture-fest.zip"
FEST_SHA = "a" * 64
MAPPING_VERSION = "fixture-crosswalk"
DDINTER_RELEASE = "fixture-ddinter"
ALPHA_INGREDIENT = "fixture ingredient alpha"


class Product(NamedTuple):
    tpu: str
    gpu: str
    substance_id: str
    name: str
    ingredient: str
    atc: str


PRODUCTS = (
    Product("101", "201", "301", "Fixture Alpha", ALPHA_INGREDIENT, "A01AA01"),
    Product("102", "202", "302", "Fixture Beta", "fixture ingredient beta", "B01AA01"),
)


# A fictional product with a real ingredient and WHO ATC code, for allergy class checks (browser harness only).
CLASS_PRODUCTS = (Product("103", "203", "303", "Fixture Amoxicillin", "amoxicillin", "J01CA04"),)


def selected_medications() -> list[dict]:
    return [
        {"name": product.name, "code": product.tpu, "code_system": "tmt", "tmt_release": TMT_RELEASE, "route": "oral"}
        for product in PRODUCTS
    ]


def write_references(root: Path, *, allergy_classes: bool = False) -> dict[str, Path]:
    """Write the fixture references. `allergy_classes` adds CLASS_PRODUCTS and their FEST ingredient ATCs."""
    products = PRODUCTS + (CLASS_PRODUCTS if allergy_classes else ())
    catalogue = root / "catalogue-fixture.json"
    fest = root / "fest-fixture"
    ddinter = root / "ddinter-fixture.json"
    fest.mkdir()
    source_hashes = {
        key: str(i) * 64 for i, key in enumerate(
            ("snapshot", "master", "substances", "GPUtoTPU", "GPtoGPU", "VTMtoGP", "SUBStoVTM"), start=1,
        )
    }
    catalogue.write_text(json.dumps({
        "schema": 1,
        "release": TMT_RELEASE,
        "source_sha256": source_hashes,
        "products": [
            {"tpu": product.tpu, "gpu": product.gpu, "label": f"{product.name} (10 mg tablet)",
             "trade_name": product.name, "generic_name": product.ingredient, "strength": "10 mg", "form": "tablet",
             "coverage": "complete", "substances": [[product.substance_id, product.ingredient]]}
            for product in products
        ],
    }))

    mapping_files = source_hashes.copy()
    mapping_files["tpu_snapshot"] = mapping_files.pop("snapshot")
    mapping_files["fest_zip"] = FEST_SHA
    with closing(sqlite3.connect(fest / "tmt-fest-mapping.sqlite")) as db, db:
        db.executescript("""
            CREATE TABLE metadata (key TEXT, value TEXT);
            CREATE TABLE product (tpu TEXT, active_tmt INTEGER, composition_status TEXT, ddi_status TEXT,
                                  fest_form TEXT, fest_route TEXT);
            CREATE TABLE ingredient (tpu TEXT, subs_id TEXT, name TEXT);
            CREATE TABLE product_atc (tpu TEXT, atc TEXT);
        """)
        db.executemany("INSERT INTO metadata VALUES (?, ?)", {
            "source_files_json": json.dumps(mapping_files), "tmt_release": TMT_RELEASE,
            "fest_sha256": FEST_SHA, "mapping_version": MAPPING_VERSION, "mapping_sha256": "b" * 64,
        }.items())
        for product in products:
            db.execute("INSERT INTO product VALUES (?, 1, 'complete', 'mapped', '53', '53')", (product.tpu,))
            db.execute(
                "INSERT INTO ingredient VALUES (?, ?, ?)", (product.tpu, product.substance_id, product.ingredient),
            )
            db.execute("INSERT INTO product_atc VALUES (?, ?)", (product.tpu, product.atc))

    with closing(sqlite3.connect(fest / "fest-interactions.sqlite")) as db, db:
        db.executescript("""
            CREATE TABLE source (archive_filename TEXT, sha256 TEXT);
            CREATE TABLE unassessed (entry_xml TEXT);
            CREATE TABLE citation (rule_id TEXT, citation_no TEXT, url TEXT);
            CREATE TABLE rule (id TEXT, relevance_no TEXT, clinical_consequence_no TEXT, updated TEXT, entry_xml TEXT);
            CREATE TABLE atc_member (rule_id TEXT, side INTEGER, atc TEXT);
            INSERT INTO rule VALUES ('fixture-rule', 'Forholdsregler bør tas', 'Fixture consequence', '2000-01-01',
                                     '<Entry><Interaksjon/></Entry>');
            INSERT INTO citation VALUES ('fixture-rule', 'Fixture citation', 'https://example.invalid/fest');
        """)
        db.execute("INSERT INTO source VALUES (?, ?)", (FEST_RELEASE, FEST_SHA))
        db.executemany("INSERT INTO atc_member VALUES ('fixture-rule', ?, ?)", [
            (side, product.atc) for side, product in enumerate(PRODUCTS, start=1)
        ])
    (fest / "ingredient-routes.json.gz").write_bytes(gzip.compress(json.dumps({
        "format_version": 2, "fest_sha256": FEST_SHA, "blocked": {},
        "ingredients": {product.ingredient: {"53": {product.atc: {"53": f"ID_FIXTURE_{product.tpu}"}}}
                        for product in products if product in CLASS_PRODUCTS},
        "parents": {}, "aliases": {}, "explicitly_oral": {},
    }).encode()))
    ddinter.write_text(json.dumps({
        "schema": 1, "release": DDINTER_RELEASE, "source_sha256": {"fixture.csv": "c" * 64},
        "drugs": {f"DDInter{i}": product.ingredient for i, product in enumerate(PRODUCTS, start=1)},
        "pairs": [["DDInter1", "DDInter2", "Major"]],
    }))
    return {"tmt_catalogue_path": catalogue, "fest_data_dir": fest, "ddinter_index_path": ddinter}


def assert_reference_screening(report: dict, row_ids: list[str]) -> None:
    assert report["tmt_release"] == TMT_RELEASE
    assert (report["fest_release"], report["fest_sha256"], report["mapping_version"]) == (
        FEST_RELEASE, FEST_SHA, MAPPING_VERSION,
    )
    assert report["ddinter_release"] == DDINTER_RELEASE
    [pair] = report["pairs"]
    assert pair["row_ids"] == row_ids
    assert pair["status"] == pair["fest_status"] == pair["ddinter"]["status"] == "potential"
    [fest_hit] = pair["interactions"]
    assert fest_hit["rule_id"] == "fixture-rule"
    assert fest_hit["matched_atcs"] == [["A01AA01"], ["B01AA01"]]
    assert fest_hit["references"] == [{"title": "Fixture citation", "url": "https://example.invalid/fest"}]
    [ddinter_hit] = pair["ddinter"]["interactions"]
    assert ddinter_hit["drug_ids"] == ["DDInter1", "DDInter2"]
    assert ddinter_hit["severity"] == "Major"
