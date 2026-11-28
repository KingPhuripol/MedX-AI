"""Red-flag synthetic-0.5: NEWS2 (RCP chart 1, SpO2 scale 1) from one Vitals item."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest
from conftest import SYN, vitals
from medx_contracts import examples as ex
from medx_contracts.data import Consciousness, Vitals
from medx_contracts.graph import GraphNode
from medx_contracts.model_io import RunContext
from medx_contracts.nodes import NodeKind
from medx_contracts.outputs import Alerts, AlertSeverity, NodeOutput
from pydantic import TypeAdapter

from medx_graph import demo_profile
from medx_graph.nodes import red_flag

AT = datetime(2026, 11, 12, 9, 10, tzinfo=ex.BKK)
NEWS2_IDS = {"news2.score_ge_7", "news2.score_ge_5", "news2.single_parameter_3"}
# A complete item that scores 0 everywhere.
NORMAL = {"resp_rate": 16, "spo2": 98, "supplemental_oxygen": False, "sbp": 120, "heart_rate": 70,
          "consciousness": Consciousness.ALERT, "temp_c": 37.0}


def run(inputs: list, version: str | None = None) -> Alerts:
    ref = demo_profile().provider(NodeKind.RED_FLAG)
    if version:
        ref = ref.model_copy(update={"model_version": version})
    node = GraphNode(node_id="red_flag", kind=NodeKind.RED_FLAG, provider=ref, input_item_ids=["x"])
    ctx = RunContext(graph_id="g", node_id="red_flag", kind=NodeKind.RED_FLAG, produced_at=AT, id_prefix="o-g-rf")
    (out,) = asyncio.run(red_flag.run_red_flag(node, ctx, inputs)).outputs
    return out


def points(**values) -> dict[str, int | None]:
    out = run([vitals(**values)])
    assert out.early_warning is not None
    return {p.parameter.value: p.points for p in out.early_warning.parameters}


def news2_alerts(out: Alerts):
    return [a for a in out.alerts if a.rule_id in NEWS2_IDS]


BANDS = [
    ("resp_rate", [(8, 3), (9, 1), (11, 1), (12, 0), (20, 0), (21, 2), (24, 2), (25, 3)]),
    ("spo2", [(91, 3), (92, 2), (93, 2), (94, 1), (95, 1), (96, 0)]),
    ("sbp", [(90, 3), (91, 2), (100, 2), (101, 1), (110, 1), (111, 0), (219, 0), (220, 3)]),
    ("heart_rate", [(40, 3), (41, 1), (50, 1), (51, 0), (90, 0), (91, 1), (110, 1), (111, 2), (130, 2), (131, 3)]),
    ("temp_c", [(35.0, 3), (35.1, 1), (36.0, 1), (36.1, 0), (38.0, 0), (38.1, 1), (39.0, 1), (39.1, 2)]),
]


@pytest.mark.parametrize(("field", "value", "expected"), [(f, v, p) for f, rows in BANDS for v, p in rows])
def test_band_boundaries(field, value, expected):
    assert points(**{field: value})[field] == expected


@pytest.mark.parametrize(("oxygen", "expected", "text"), [(True, 2, "on oxygen"), (False, 0, "room air")])
def test_supplemental_oxygen(oxygen, expected, text):
    out = run([vitals(supplemental_oxygen=oxygen)])
    part = out.early_warning.parameters[2]
    assert (part.parameter.value, part.points, part.value) == ("supplemental_oxygen", expected, text)


@pytest.mark.parametrize("level", list(Consciousness))
def test_each_acvpu_value(level):
    out = run([vitals(consciousness=level)])
    part = out.early_warning.parameters[5]
    assert (part.points, part.value) == (0 if level == Consciousness.ALERT else 3, level.value)


def test_rounding_before_banding():
    out = run([vitals(resp_rate=20.5, temp_c=38.05, spo2=95.5, heart_rate=90.4)])
    by = {p.parameter.value: p for p in out.early_warning.parameters}
    assert (by["resp_rate"].value, by["resp_rate"].points) == ("21", 2)
    assert (by["temp_c"].value, by["temp_c"].points) == ("38.1", 1)
    assert (by["spo2"].value, by["spo2"].points) == ("96", 0)
    assert (by["heart_rate"].value, by["heart_rate"].points) == ("90", 0)


def test_complete_zero_has_a_score_and_no_news2_alert():
    out = run([vitals(**NORMAL)])
    ew = out.early_warning
    assert (ew.score, ew.complete, ew.vitals_item_id) == (0, True, "it-v2")
    assert news2_alerts(out) == []
    assert not any(a.rule_id.startswith("coverage.news2") for a in out.alerts)


def test_score_5_to_6_with_one_three_is_one_warning():
    out = run([vitals(**{**NORMAL, "resp_rate": 26, "spo2": 94, "heart_rate": 100})])  # 3 + 1 + 1
    assert out.early_warning.score == 5
    (alert,) = news2_alerts(out)
    assert (alert.rule_id, alert.severity, alert.evidence) == ("news2.score_ge_5", AlertSeverity.WARNING, ["it-v2"])
    assert alert.message.startswith("NEWS2 5 (respiratory rate 26 scores 3")


def test_score_7_or_more_is_critical():
    out = run([vitals(**{**NORMAL, "resp_rate": 26, "spo2": 93, "supplemental_oxygen": True, "heart_rate": 120})])
    assert out.early_warning.score == 9
    (alert,) = news2_alerts(out)
    assert (alert.rule_id, alert.severity) == ("news2.score_ge_7", AlertSeverity.CRITICAL)
    assert alert.message.startswith("NEWS2 9 (respiratory rate 26 scores 3, SpO2 93 scores 2, on supplemental oxygen scores 2")


def test_single_three_below_five_warns_once():
    out = run([vitals(**{**NORMAL, "sbp": 85})])
    assert out.early_warning.score == 3
    (alert,) = news2_alerts(out)
    assert (alert.rule_id, alert.severity) == ("news2.single_parameter_3", AlertSeverity.WARNING)


def test_low_score_without_a_three_raises_nothing():
    out = run([vitals(**{**NORMAL, "spo2": 95, "heart_rate": 95})])
    assert out.early_warning.score == 2 and news2_alerts(out) == []


def test_partial_score_is_a_lower_bound_and_thresholds_apply():
    out = run([vitals(resp_rate=26, spo2=91)])  # 3 + 3, five parameters missing
    ew = out.early_warning
    assert (ew.score, ew.complete) == (6, False)
    assert all(p.value is None and p.points is None for p in ew.parameters[2:])
    (alert,) = news2_alerts(out)
    assert alert.rule_id == "news2.score_ge_5" and alert.message.startswith("NEWS2 at least 6 (")
    (cov,) = [a for a in out.alerts if a.rule_id == "coverage.news2_incomplete"]
    assert cov.severity == AlertSeverity.INFO and cov.evidence == ["it-v2"]
    for word in ("oxygen use", "systolic BP", "heart rate", "consciousness", "temperature"):
        assert word in cov.message
    assert "respiratory rate" not in cov.message


def test_newest_eligible_item_skips_a_newer_weight_only_row():
    older = vitals("it-old", minutes=5, **NORMAL)
    newer_weight = vitals("it-w", minutes=30, weight_kg=70)
    out = run([newer_weight, older])
    assert out.early_warning.vitals_item_id == "it-old"
    assert not any(a.rule_id.startswith("coverage.news2_not") for a in out.alerts)


def test_gaps_are_never_filled_from_another_row():
    older = vitals("it-old", minutes=5, **NORMAL)
    newer = vitals("it-new", minutes=30, resp_rate=30)
    out = run([older, newer])
    ew = out.early_warning
    assert ew.vitals_item_id == "it-new" and ew.score == 3 and not ew.complete


def test_event_time_orders_before_available_at():
    base = {"patient_id": ex.PATIENT, "encounter_id": ex.ENCOUNTER, "source": SYN}
    late_taken_early = Vitals(item_id="it-a", available_at=ex.T0 + timedelta(hours=3),
                              event_time=ex.T0 + timedelta(minutes=1), resp_rate=10, **base)
    early_taken_late = Vitals(item_id="it-b", available_at=ex.T0 + timedelta(hours=2),
                              event_time=ex.T0 + timedelta(hours=1), resp_rate=30, **base)
    out = run([late_taken_early, early_taken_late])
    assert out.early_warning.vitals_item_id == "it-b"


def test_no_eligible_vitals_is_a_coverage_note():
    out = run([vitals(weight_kg=70), vitals("it-v3", dbp=80, pain_score=2)])
    assert out.early_warning is None
    (cov,) = [a for a in out.alerts if a.rule_id == "coverage.news2_not_scored"]
    assert cov.severity == AlertSeverity.INFO and cov.evidence == ["it-v2", "it-v3"]
    assert news2_alerts(out) == []


def test_no_vitals_only_the_existing_coverage_alert():
    out = run([])
    assert out.early_warning is None
    assert [a.rule_id for a in out.alerts if "vitals" in a.rule_id or "news2" in a.rule_id] == ["coverage.no_vitals"]


def test_existing_threshold_rules_still_run_alongside():
    out = run([vitals(**{**NORMAL, "spo2": 88})])
    assert "vitals.spo2_lt_90" in {a.rule_id for a in out.alerts}


def test_early_warning_round_trips_through_node_output_json():
    out = run([vitals(resp_rate=26, spo2=93, temp_c=38.4, supplemental_oxygen=True)])
    adapter = TypeAdapter(NodeOutput)
    back = adapter.validate_json(adapter.dump_json(out))
    assert back == out and back.early_warning == out.early_warning
    assert back.early_warning.parameters[6].value == "38.4"


# ---------------------------------------------------------------- frozen: synthetic-0.4


@pytest.mark.parametrize("version", ["synthetic-0.4", "synthetic-0.3"])
def test_older_rule_sets_never_run_news2(version):
    out = run([vitals(**{**NORMAL, "resp_rate": 30, "spo2": 90, "heart_rate": 140})], version=version)
    assert out.rule_set_version == version
    assert out.early_warning is None
    assert not any(a.rule_id in NEWS2_IDS or a.rule_id.startswith("coverage.news2") for a in out.alerts)
    assert "vitals.spo2_lt_92" in {a.rule_id for a in out.alerts}
    assert "early_warning" not in out.model_dump(mode="json")
