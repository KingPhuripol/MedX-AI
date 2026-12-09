"""The case file: the synthetic fixture and what the loader refuses."""

from __future__ import annotations

import json

import pytest
from conftest import FIXTURE
from medx_contracts.outputs import MedicationIssueType

from medx_eval.cases import Gold, load_cases


def test_the_fixture_covers_each_kind_of_case(cases):
    assert len(cases) == 12
    assert len({c.patient_id for c in cases}) == 12
    departments = {d for c in cases for d in c.gold.departments[:1]}
    assert departments == {"emergency", "internal_medicine", "surgery", "orthopedics", "pediatrics",
                           "obstetrics_gynecology", "ent", "neurology"}
    assert sum(c.gold.abstain for c in cases) == 1
    assert sum(bool(c.gold.red_flags) for c in cases) == 3
    issues = {t for c in cases for t in c.gold.medication_issues or []}
    assert issues == {MedicationIssueType.ALLERGY_CONFLICT, MedicationIssueType.DUPLICATE_THERAPY}
    assert sum(c.gold.medication_issues == [] for c in cases) == 1  # a clean order: no issue expected


def test_the_fixture_is_synthetic_and_external_allowed(cases):
    for case in cases:
        for item in case.items:
            assert item.source.kind.value in {"synthetic", "voice_agent", "staff_entry"}
            assert item.data_policy.value == "external_allowed"


def test_limit_keeps_the_first_cases_in_file_order():
    assert [c.patient_id for c in load_cases(FIXTURE, limit=3)] == ["p-eval-001", "p-eval-002", "p-eval-003"]


def first_line() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8").splitlines()[0])


def write(tmp_path, *lines: dict | str):
    path = tmp_path / "cases.jsonl"
    path.write_text("\n".join(x if isinstance(x, str) else json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    return path


def test_blank_lines_are_skipped_and_a_bad_line_is_named(tmp_path):
    good = first_line()
    assert len(load_cases(write(tmp_path, good, "", dict(good, patient_id="p-2", items=[])))) == 2
    with pytest.raises(ValueError, match=r"cases.jsonl:2:"):
        load_cases(write(tmp_path, good, "{not json"))


def test_one_line_per_patient(tmp_path):
    good = first_line()
    with pytest.raises(ValueError, match="appears twice"):
        load_cases(write(tmp_path, good, good))


def test_an_item_after_the_assessment_time_is_time_leakage(tmp_path):
    good = first_line()
    good["assessment_time"] = "2026-12-01T09:00:00+07:00"  # before the vitals and the intake became available
    with pytest.raises(ValueError, match="time leakage"):
        load_cases(write(tmp_path, good))


def test_another_patients_item_is_refused(tmp_path):
    good = first_line()
    good["patient_id"] = "someone-else"
    with pytest.raises(ValueError, match="belongs to patient"):
        load_cases(write(tmp_path, good))


def test_an_empty_file_is_an_error(tmp_path):
    with pytest.raises(ValueError, match="no cases"):
        load_cases(write(tmp_path))


def test_gold_rules():
    with pytest.raises(ValueError, match="labels nothing"):
        Gold()
    with pytest.raises(ValueError, match="no gold department"):
        Gold(abstain=True, departments=["emergency"])
    g = Gold(departments=[" Internal Medicine "], red_flags=["Vitals.SpO2_lt_90", "vitals.spo2_lt_90"])
    assert g.departments == ["internal_medicine"] and g.red_flags == ["vitals.spo2_lt_90"]
    assert Gold(red_flags=[]).t1_labelled is False and Gold(abstain=True).t1_labelled is True
