"""Configured pharmacy references and the authenticated medication endpoints."""

import hashlib
import sqlite3
from contextlib import closing

import pytest

from medx_backend import pharmacy
from medx_backend.config import Settings

from .conftest import login
from .pharmacy_fixtures import (
    ALPHA_INGREDIENT,
    DDINTER_RELEASE,
    FEST_RELEASE,
    FEST_SHA,
    TMT_RELEASE,
    assert_reference_screening,
    selected_medications,
)


def test_load_configured_pharmacy_references(pharmacy_paths):
    refs = pharmacy.load_pharmacy(Settings(_env_file=None, **pharmacy_paths))
    assert refs.catalogue.release == TMT_RELEASE
    assert refs.catalogue.product_codes == {"101", "102"}
    assert (refs.fest.release, refs.fest.sha256) == (FEST_RELEASE, FEST_SHA)
    assert refs.ddinter.release == DDINTER_RELEASE
    assert refs.ddinter.sha256 == hashlib.sha256(pharmacy_paths["ddinter_index_path"].read_bytes()).hexdigest()


def test_reject_fest_rules_from_a_different_release(pharmacy_paths):
    fest_db = pharmacy_paths["fest_data_dir"] / "fest-interactions.sqlite"
    with closing(sqlite3.connect(fest_db)) as db, db:
        db.execute("UPDATE source SET sha256 = ?", ("d" * 64,))

    with pytest.raises(ValueError, match="crosswalk and FEST rules come from different releases"):
        pharmacy.load_pharmacy(Settings(_env_file=None, **pharmacy_paths))


def screening_request() -> dict:
    return {"rows": [
        {"row_id": row_id, "medication": medication}
        for row_id, medication in zip(("first", "second"), selected_medications(), strict=True)
    ]}


def test_pharmacist_can_search_and_screen_configured_references(pharmacy_client):
    headers = login(pharmacy_client, "pharmacist-demo")
    result = pharmacy_client.get(
        "/medications/catalogue", headers=headers, params={"q": "Fixture Alpha", "strength": "10 mg", "form": "tablet"},
    )
    assert result.status_code == 200, result.text
    catalogue = result.json()
    assert catalogue["tmt_release"] == TMT_RELEASE
    [product] = catalogue["products"]
    assert (product["tpu"], product["trade_name"], product["composition_status"]) == (
        "101", "Fixture Alpha", "complete",
    )

    result = pharmacy_client.post("/medications/screen", headers=headers, json=screening_request())
    assert result.status_code == 200, result.text
    assert_reference_screening(result.json(), ["first", "second"])


def test_medication_endpoints_report_unavailable_catalogue(client):
    headers = login(client, "pharmacist-demo")
    catalogue = client.get("/medications/catalogue", headers=headers, params={"q": "Fixture Alpha"})
    screening = client.post("/medications/screen", headers=headers, json=screening_request())
    for result in (catalogue, screening):
        assert result.status_code == 503, result.text
        assert result.json()["code"] == "catalogue_unavailable"


def test_doctor_sees_a_draft_allergy_conflict_before_saving(pharmacy_client):
    headers = login(pharmacy_client, "doctor-demo")
    body = {**screening_request(), "allergens": [ALPHA_INGREDIENT]}
    result = pharmacy_client.post("/medications/allergy-check", headers=headers, json=body)
    assert result.status_code == 200, result.text
    check = result.json()
    assert check["tmt_release"] == TMT_RELEASE
    assert [(i["rule_id"], [d["name"] for d in i["drugs"]]) for i in check["issues"]] == [
        ("pharma.tmt.allergy_overlap", ["Fixture Alpha"])]
    clear = pharmacy_client.post("/medications/allergy-check", headers=headers, json=screening_request())
    assert clear.status_code == 200 and clear.json()["issues"] == []


def test_draft_allergy_check_needs_the_catalogue(client):
    headers = login(client, "doctor-demo")
    result = client.post("/medications/allergy-check", headers=headers, json=screening_request())
    assert result.status_code == 503 and result.json()["code"] == "catalogue_unavailable"
