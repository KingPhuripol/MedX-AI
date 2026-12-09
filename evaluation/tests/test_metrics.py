"""Metrics with hand-computed values, and the bootstrap (seeded, paired, patient-level)."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime

import pytest
from medx_contracts.common import DataPolicy, Source, SourceKind
from medx_contracts.data import Vitals
from medx_contracts.outputs import MedicationIssueType as M

from medx_eval.cases import EvalCase, Gold
from medx_eval.metrics import bootstrap, build_metrics, patient_stats
from medx_eval.outcome import PatientOutcome

NOW = datetime(2026, 12, 1, tzinfo=UTC)


def case(pid: str, **gold) -> EvalCase:
    item = Vitals(item_id=f"{pid}-v", patient_id=pid, encounter_id="e", available_at=NOW,
                  source=Source(kind=SourceKind.STAFF_ENTRY), data_policy=DataPolicy.EXTERNAL_ALLOWED, heart_rate=80)
    return EvalCase(patient_id=pid, encounter_id="e", assessment_time=NOW, items=[item], gold=Gold(**gold))


def score(pairs: list[tuple[EvalCase, PatientOutcome]]) -> dict[str, float | None]:
    rows = [patient_stats(c, o) for c, o in pairs]
    cols = sorted({k for r in rows for k in r})
    totals = {c: sum(r.get(c, 0.0) for r in rows) for c in cols}
    t = defaultdict(float, totals)
    return {name: fn(t) for name, fn in build_metrics(cols).items()}


def test_department_accuracy_macro_f1_and_abstention():
    # gold:      A       A       B       B       C(or D)  abstain  abstain  A
    # system:    A       B       B       B       D        abstain  answers  (abstains on an answerable case)
    pairs = [
        (case("1", departments=["a"]), PatientOutcome("1", department="a")),
        (case("2", departments=["a"]), PatientOutcome("2", department="b")),
        (case("3", departments=["b"]), PatientOutcome("3", department="b")),
        (case("4", departments=["b"]), PatientOutcome("4", department="b")),
        (case("5", departments=["c", "d"]), PatientOutcome("5", department="d")),  # any accepted code is right
        (case("6", abstain=True), PatientOutcome("6", abstained=True)),
        (case("7", abstain=True), PatientOutcome("7", department="a")),
        (case("8", departments=["a"]), PatientOutcome("8", abstained=True)),
    ]
    m = score(pairs)
    assert m["department.accuracy"] == pytest.approx(4 / 5)  # right: 1, 3, 4, 5 of the 5 answered gold cases
    assert m["department.accuracy_incl_abstain"] == pytest.approx(4 / 6)  # case 8 has a gold department: wrong
    # classes: a tp=1 fp=0 fn=2 (case 2 wrong, case 8 abstained) -> 1/2; b tp=2 fp=1 fn=0 -> 4/5;
    # c tp=1 -> 1.0 (the main label of case 5)
    assert m["department.f1.a"] == pytest.approx(1 / 2)
    assert m["department.f1.b"] == pytest.approx(0.8)
    assert m["department.f1.c"] == pytest.approx(1.0)
    assert m["department.macro_f1"] == pytest.approx((1 / 2 + 0.8 + 1.0) / 3)
    # answered: 1, 2, 3, 4, 5, 7 of 8 T1 cases; right among them: 1, 3, 4, 5
    assert m["abstention.coverage"] == pytest.approx(6 / 8)
    assert m["abstention.accuracy_on_answered"] == pytest.approx(4 / 6)
    assert m["abstention.recall"] == pytest.approx(1 / 2)
    assert m["abstention.false_abstention_rate"] == pytest.approx(1 / 6)


def test_a_department_whose_patients_all_abstained_still_counts_in_macro_f1():
    pairs = [
        (case("1", departments=["cardiology"]), PatientOutcome("1", department="cardiology")),
        (case("2", departments=["neurology"]), PatientOutcome("2", abstained=True)),
    ]
    m = score(pairs)
    assert m["department.f1.neurology"] == pytest.approx(0.0)
    assert m["department.macro_f1"] == pytest.approx(0.5)


def test_accuracy_including_abstention_counts_an_abstention_as_wrong():
    pairs = [(case("1", departments=["a"]), PatientOutcome("1", department="a")),
             (case("2", departments=["a"]), PatientOutcome("2", abstained=True))]
    m = score(pairs)
    assert m["department.accuracy"] == 1.0 and m["department.accuracy_incl_abstain"] == 0.5


def test_a_failed_t1_counts_as_unanswered_and_in_the_failure_rate():
    m = score([(case("1", departments=["a"]), PatientOutcome("1", t1_failed=True))])
    assert m["abstention.coverage"] == 0.0 and m["t1.failure_rate"] == 1.0 and m["department.accuracy"] is None


def test_red_flag_recall_precision_and_per_flag():
    pairs = [
        (case("1", red_flags=["f1", "f2"]), PatientOutcome("1", red_flags=["f1", "f2"])),
        (case("2", red_flags=["f1", "f2"]), PatientOutcome("2", red_flags=["f1"])),  # misses f2
        (case("3", red_flags=[]), PatientOutcome("3", red_flags=["f1"])),  # false alarm
        (case("4", red_flags=["f3"]), PatientOutcome("4", red_flags=None)),  # nothing came back: all missed
    ]
    m = score(pairs)
    assert m["red_flag.recall"] == pytest.approx(3 / 5)  # found f1, f2, f1 of f1, f2, f1, f2, f3
    assert m["red_flag.precision"] == pytest.approx(3 / 4)
    assert m["red_flag.patient_recall"] == pytest.approx(1 / 3)  # patients 1, 2, 4 have gold flags; only 1 got all
    assert m["red_flag.recall.f1"] == pytest.approx(1.0) and m["red_flag.precision.f1"] == pytest.approx(2 / 3)
    assert m["red_flag.recall.f2"] == pytest.approx(1 / 2) and m["red_flag.precision.f2"] == pytest.approx(1.0)
    assert m["red_flag.recall.f3"] == 0.0 and m["red_flag.precision.f3"] is None


def test_pharma_issues_are_counted_per_type_and_not_checked_is_ignored():
    pairs = [
        (case("1", medication_issues=[M.ALLERGY_CONFLICT, M.DOSE_MISMATCH]),
         PatientOutcome("1", issues=["allergy_conflict", "not_checked"])),
        (case("2", medication_issues=[]), PatientOutcome("2", issues=["duplicate_therapy", "allergy_conflict"])),
        (case("3", medication_issues=[M.DUPLICATE_THERAPY, M.DUPLICATE_THERAPY]),
         PatientOutcome("3", issues=["duplicate_therapy"])),
        (case("4", medication_issues=[M.OMISSION]), PatientOutcome("4", t3_failed=True)),
    ]
    m = score(pairs)
    assert m["pharma.recall.allergy_conflict"] == 1.0 and m["pharma.precision.allergy_conflict"] == 0.5
    assert m["pharma.recall.dose_mismatch"] == 0.0 and m["pharma.precision.dose_mismatch"] is None
    assert m["pharma.recall.duplicate_therapy"] == 0.5 and m["pharma.precision.duplicate_therapy"] == 0.5
    assert m["pharma.recall.omission"] == 0.0
    assert m["pharma.recall"] == pytest.approx(2 / 5) and m["pharma.precision"] == pytest.approx(2 / 4)
    assert "pharma.recall.not_checked" not in m and m["pharma.failure_rate"] == 0.25


def test_cost_and_replay_metrics():
    pairs = [
        (case("1", red_flags=[]), PatientOutcome("1", model_calls=2, wall_s=1.0, replay={"graphs": 2, "zero_calls": 2, "exact": 2})),
        (case("2", red_flags=[]), PatientOutcome("2", model_calls=4, wall_s=3.0, replay={"graphs": 1, "zero_calls": 1, "exact": 0})),
    ]
    m = score(pairs)
    assert m["cost.model_calls_per_patient"] == 3.0 and m["cost.wall_time_s_per_patient"] == 2.0
    assert m["replay.zero_call_rate"] == 1.0 and m["replay.exact_rate"] == pytest.approx(2 / 3)


def test_an_unlabelled_stage_is_not_scored():
    m = score([(case("1", red_flags=["f"]), PatientOutcome("1", department="a", issues=["omission"], red_flags=["f"]))])
    assert m["department.accuracy"] is None and m["pharma.recall"] is None and m["red_flag.recall"] == 1.0


# ---------------------------------------------------------------- bootstrap


def rows(correct: list[int]) -> list[dict[str, float]]:
    return [patient_stats(case(str(i), departments=["a"]), PatientOutcome(str(i), department="a" if ok else "b"))
            for i, ok in enumerate(correct)]


def test_the_bootstrap_is_deterministic_for_a_seed_and_changes_with_it():
    data = {"x": rows([1, 1, 0, 1, 0, 1, 1, 0, 1, 1] * 4)}
    a, b = bootstrap(data, n_boot=200, seed=7), bootstrap(data, n_boot=200, seed=7)
    assert a.arms == b.arms
    c = bootstrap(data, n_boot=200, seed=8)
    assert c.arms["x"]["department.accuracy"].value == a.arms["x"]["department.accuracy"].value  # same data
    assert c.arms != a.arms  # different resamples, so some interval differs


def test_the_interval_brackets_the_estimate_and_narrows_with_more_patients():
    small = bootstrap({"x": rows([1, 0] * 10)}, n_boot=500, seed=1).arms["x"]["department.accuracy"]
    large = bootstrap({"x": rows([1, 0] * 200)}, n_boot=500, seed=1).arms["x"]["department.accuracy"]
    assert small.value == large.value == 0.5
    assert small.lo < 0.5 < small.hi and large.lo < 0.5 < large.hi
    assert (large.hi - large.lo) < (small.hi - small.lo)


def test_all_correct_has_a_zero_width_interval_and_n_boot_zero_gives_no_interval():
    est = bootstrap({"x": rows([1] * 8)}, n_boot=100, seed=0).arms["x"]["department.accuracy"]
    assert (est.value, est.lo, est.hi) == (1.0, 1.0, 1.0)
    none = bootstrap({"x": rows([1, 0])}, n_boot=0).arms["x"]["department.accuracy"]
    assert none.value == 0.5 and none.lo is None and none.hi is None


def test_resampling_is_by_patient_not_by_item():
    # One patient with three gold flags, all missed, and three patients with none: each patient is one unit, so a
    # resample either has the bad patient (weighted by how often it was drawn) or not. Recall is 0 or undefined.
    pairs = [(case("1", red_flags=["a", "b", "c"]), PatientOutcome("1", red_flags=[]))] + [
        (case(str(i), red_flags=[]), PatientOutcome(str(i), red_flags=[])) for i in range(2, 5)]
    res = bootstrap({"x": [patient_stats(c, o) for c, o in pairs]}, n_boot=300, seed=3)
    est = res.arms["x"]["red_flag.recall"]
    assert est.value == 0.0 and (est.lo, est.hi) == (0.0, 0.0)  # draws without patient 1 are undefined, not 1.0


def test_paired_difference_uses_the_same_resamples():
    good, bad = rows([1] * 10), rows([1] * 6 + [0] * 4)
    res = bootstrap({"good": good, "bad": bad}, n_boot=300, seed=5, pairs=[("bad", "good")])
    d = res.diffs[("bad", "good")]["department.accuracy"]
    assert d.value == pytest.approx(0.4)
    assert d.lo > 0 and d.hi <= 1.0  # `good` is 1.0 in every resample and `bad` never exceeds it
    assert res.arms["good"]["department.accuracy"].lo == 1.0


def test_arms_must_cover_the_same_patients():
    with pytest.raises(ValueError, match="same, non-zero number"):
        bootstrap({"a": rows([1, 0]), "b": rows([1])})
    with pytest.raises(ValueError, match="unknown arm"):
        bootstrap({"a": rows([1])}, pairs=[("a", "zzz")])


def test_the_bootstrap_scales_to_many_patients():
    big = rows([1, 1, 0, 1]) * 5000  # 20,000 patients
    est = bootstrap({"x": big}, n_boot=100, seed=0).arms["x"]["department.accuracy"]
    assert est.value == 0.75 and 0.74 < est.lo < est.hi < 0.76
