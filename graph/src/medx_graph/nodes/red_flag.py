"""Red-flag Node rules on raw measured Vitals (S1-R74).

SYNTHETIC THRESHOLDS, NOT CLINICALLY VALIDATED. They exist so the demo and the tests have a
working Red-flag Node. The real rule content is proposal question D8/D16 and needs the
clinical advisor's sign-off before any use beyond synthetic data.

Rule set version RULE_SET_VERSION goes into Alerts.rule_set_version and must equal the
Provider's model_version, so it lands in the CacheKey.

v0.1 reads only the raw Vitals items the node gets directly. The Compiler and Executor give it
only deterministic inputs (raw vitals, rules Readers), never model Reader Findings, so a stalled
model never delays the Alerts.

synthetic-0.2 (25 Nov 2026) adds:
- symptom rules on what the patient said, in Thai and English (`red_flag_symptoms`): chest pain,
  stroke signs, severe breathing difficulty, loss of consciousness, seizure, severe bleeding,
  airway swelling and suicidal thoughts. They read the raw chief complaint and the labelled
  patient turns of an intake conversation, never a model's extraction;
- a shock index rule (heart rate / systolic BP >= 1.0 in the same Vitals item, WARNING).

synthetic-0.3 (26 Nov 2026) reads a relative's turn as being about the patient: "คุณพ่อเจ็บหน้าอกอยู่ตอนนี้ค่ะ"
from the relative who brought him in raised nothing in 0.2, because the relation word read as another
person. It now raises a WARNING, like every relative turn, and so does a relative's bare "yes" to the
agent's question. Graphs pinned to 0.2 keep the 0.2 behaviour.

synthetic-0.4 (27 Nov 2026) closes the other gaps the card-first synthetic set found: siblings count as
another person, Thai cues around English phrases count, more denial and list forms, clause-wide doubt,
yesterday / last night as past cues, Thai worry as a hypothetical, and common wording added to the
lexicon (`red_flag_symptoms`). Graphs pinned to 0.2 or 0.3 keep their behaviour.

synthetic-0.5 (28 Nov 2026) adds the NEWS2 early warning score (RCP NEWS2 chart 1, SpO2 scale 1 only; scale 2
for hypercapnic respiratory failure is out of scope). It scores ONE Vitals item, the newest one that has any of the
seven NEWS2 values, and never fills a gap from another item. The thresholds follow the RCP NEWS2 charts but stay
synthetic until the clinical advisor signs them off. Graphs pinned to 0.4 or older never run NEWS2.
synthetic-0.6 (9 Dec 2026) adds the `symptom.thunderclap_headache` rule (worst-ever sudden headache, stiff neck;
symptom level 5). 0.5 and older do not run it.

Coverage Alerts (INFO) say when a group of rules could not be checked: no Vitals item at all, Vitals
items with none of the values the rules read (e.g. weight only), no heart rate and systolic BP in
the same Vitals item, no intake text, or intake text with nothing the symptom rules can read.
"""

from __future__ import annotations

import operator
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from medx_contracts.data import ClinicalText, Consciousness, Vitals
from medx_contracts.graph import GraphNode
from medx_contracts.model_io import RunContext, inputs_policy
from medx_contracts.outputs import Alert, Alerts, AlertSeverity, EarlyWarningPart, EarlyWarningScore, News2Parameter

from ..ports import CallBudget, FailureKind, NodeFailure, NodeResult
from . import red_flag_symptoms

PROVIDER_NAME = "rules:redflag"
RULE_SET_VERSION = "synthetic-0.6"
LEGACY_VERSIONS = frozenset({"synthetic-0.1", "synthetic-0.2", "synthetic-0.3", "synthetic-0.4", "synthetic-0.5"})
"""Older rule sets this handler still runs exactly, so graphs compiled before an upgrade can finish, recover
and be regenerated: 0.1 is the 12 vital-sign thresholds only; 0.2 skips a relative's mention of the patient by
their relation; 0.3 reads it but lacks the 0.4 gap fixes; 0.4 lacks NEWS2; 0.5 lacks the thunderclap rule."""
SYMPTOM_LEVELS = {"synthetic-0.2": 2, "synthetic-0.3": 3, "synthetic-0.4": 4, "synthetic-0.5": 4, "synthetic-0.6": 5}
"""The `red_flag_symptoms` level each rule set runs."""
NEWS2_VERSIONS = frozenset({"synthetic-0.5", "synthetic-0.6"})


@dataclass(frozen=True)
class Rule:
    rule_id: str
    field: str
    label: str
    unit: str
    op: str
    threshold: float
    severity: AlertSeverity


_OPS = {"<": operator.lt, ">": operator.gt, ">=": operator.ge}
_C, _W = AlertSeverity.CRITICAL, AlertSeverity.WARNING

# For each field and direction, the first rule that matches wins, so list the most severe first.
RULES: tuple[Rule, ...] = (
    Rule("vitals.spo2_lt_90", "spo2", "SpO2", "%", "<", 90, _C),
    Rule("vitals.spo2_lt_92", "spo2", "SpO2", "%", "<", 92, _W),
    Rule("vitals.sbp_lt_90", "sbp", "Systolic BP", " mmHg", "<", 90, _C),
    Rule("vitals.sbp_ge_180", "sbp", "Systolic BP", " mmHg", ">=", 180, _W),
    Rule("vitals.hr_gt_130", "heart_rate", "Heart rate", "/min", ">", 130, _C),
    Rule("vitals.hr_gt_110", "heart_rate", "Heart rate", "/min", ">", 110, _W),
    Rule("vitals.hr_lt_40", "heart_rate", "Heart rate", "/min", "<", 40, _C),
    Rule("vitals.rr_gt_30", "resp_rate", "Respiratory rate", "/min", ">", 30, _C),
    Rule("vitals.rr_ge_24", "resp_rate", "Respiratory rate", "/min", ">=", 24, _W),
    Rule("vitals.rr_lt_8", "resp_rate", "Respiratory rate", "/min", "<", 8, _C),
    Rule("vitals.temp_ge_40", "temp_c", "Temperature", " C", ">=", 40, _C),
    Rule("vitals.temp_lt_35", "temp_c", "Temperature", " C", "<", 35, _W),
)


RULE_FIELDS: frozenset[str] = frozenset(r.field for r in RULES)

SHOCK_INDEX_RULE = "vitals.shock_index_ge_1"
SHOCK_INDEX_THRESHOLD = 1.0


def shock_index(item: Vitals) -> float | None:
    """Heart rate / systolic BP from one Vitals item, or None without both (a zero SBP gives None)."""
    if not item.heart_rate or not item.sbp:
        return None
    return item.heart_rate / item.sbp


def check_shock_index(item: Vitals) -> list[Alert]:
    value = shock_index(item)
    if value is None or value < SHOCK_INDEX_THRESHOLD:
        return []
    return [Alert(
        rule_id=SHOCK_INDEX_RULE, severity=_W, evidence=[item.item_id],
        message=f"Shock index {value:.2f} (heart rate {item.heart_rate:g}/min / systolic BP {item.sbp:g} mmHg, "
                f">= {SHOCK_INDEX_THRESHOLD:g})",
    )]


def check_vitals(item: Vitals) -> list[Alert]:
    """Alerts for one Vitals item: at most one per field and direction (the most severe)."""
    alerts: list[Alert] = []
    fired: set[tuple[str, str]] = set()
    for r in RULES:
        value = getattr(item, r.field)
        direction = "low" if r.op == "<" else "high"
        if value is None or (r.field, direction) in fired or not _OPS[r.op](value, r.threshold):
            continue
        fired.add((r.field, direction))
        alerts.append(Alert(
            rule_id=r.rule_id, severity=r.severity, evidence=[item.item_id],
            message=f"{r.label} {value:g}{r.unit} ({r.op} {r.threshold:g}{r.unit})",
        ))
    return alerts


def _measured(vitals: list[Vitals]) -> bool:
    return any(getattr(v, f) is not None for v in vitals for f in RULE_FIELDS)


def _vitals_coverage(vitals: list[Vitals]) -> list[Alert]:
    if not vitals:
        return [Alert(
            rule_id="coverage.no_vitals", severity=AlertSeverity.INFO,
            message="No vital signs reached the Red-flag Node, so no vital-sign rule was checked.",
        )]
    if not _measured(vitals):
        return [Alert(
            rule_id="coverage.no_measured_vitals", severity=AlertSeverity.INFO, evidence=[v.item_id for v in vitals],
            message="The Vitals items have none of the measured vital signs the rules check "
                    "(SpO2, BP, heart rate, respiratory rate, temperature), so no measured vital was evaluated.",
        )]
    return []


# ---------------------------------------------------------------- NEWS2 (synthetic-0.5)

NEWS2_RULES = ("news2.score_ge_7", "news2.score_ge_5", "news2.single_parameter_3")
_P = News2Parameter
_NEWS2_NAMES = {
    _P.RESP_RATE: "respiratory rate", _P.SPO2: "SpO2", _P.SUPPLEMENTAL_OXYGEN: "oxygen use",
    _P.SBP: "systolic BP", _P.HEART_RATE: "heart rate", _P.CONSCIOUSNESS: "consciousness", _P.TEMP_C: "temperature",
}


def _round_half_up(value: float, places: int) -> Decimal:
    return Decimal(repr(value)).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


def _band(value: Decimal, bands: tuple[tuple[str, int], ...]) -> int:
    """Points of the first band whose upper bound (inclusive) is at or above the value; "" means no bound."""
    for upper, points in bands:
        if upper == "" or value <= Decimal(upper):
            return points
    raise AssertionError("bands must end with an open band")


_RR = (("8", 3), ("11", 1), ("20", 0), ("24", 2), ("", 3))
_SPO2 = (("91", 3), ("93", 2), ("95", 1), ("", 0))
_SBP = (("90", 3), ("100", 2), ("110", 1), ("219", 0), ("", 3))
_HR = (("40", 3), ("50", 1), ("90", 0), ("110", 1), ("130", 2), ("", 3))
_TEMP = (("35.0", 3), ("36.0", 1), ("38.0", 0), ("39.0", 1), ("", 2))


def _numeric(value: float | None, places: int, bands: tuple[tuple[str, int], ...]) -> tuple[str, int] | None:
    if value is None:
        return None
    rounded = _round_half_up(value, places)
    return str(rounded), _band(rounded, bands)


def news2_parts(item: Vitals) -> list[EarlyWarningPart]:
    scored: dict[News2Parameter, tuple[str, int] | None] = {
        _P.RESP_RATE: _numeric(item.resp_rate, 0, _RR),
        _P.SPO2: _numeric(item.spo2, 0, _SPO2),
        _P.SUPPLEMENTAL_OXYGEN: None if item.supplemental_oxygen is None else (
            ("on oxygen", 2) if item.supplemental_oxygen else ("room air", 0)),
        _P.SBP: _numeric(item.sbp, 0, _SBP),
        _P.HEART_RATE: _numeric(item.heart_rate, 0, _HR),
        _P.CONSCIOUSNESS: None if item.consciousness is None else (
            item.consciousness.value, 0 if item.consciousness == Consciousness.ALERT else 3),
        _P.TEMP_C: _numeric(item.temp_c, 1, _TEMP),
    }
    return [EarlyWarningPart(parameter=p, value=r[0] if r else None, points=r[1] if r else None)
            for p, r in scored.items()]


def _news2_reading(part: EarlyWarningPart) -> str:
    """A scored value in words: "respiratory rate 26", "on supplemental oxygen", "consciousness new confusion"."""
    if part.parameter is _P.SUPPLEMENTAL_OXYGEN:
        return "on supplemental oxygen" if part.value == "on oxygen" else "on room air"
    return f"{_NEWS2_NAMES[part.parameter]} {part.value.replace('_', ' ')}"


def _news2_key(item: Vitals) -> tuple:
    return (item.event_time or item.available_at, item.available_at, item.item_id)


def news2_item(vitals: list[Vitals]) -> Vitals | None:
    """The newest Vitals item with at least one NEWS2 value (a weight-only row is not eligible)."""
    eligible = [v for v in vitals if any(p.points is not None for p in news2_parts(v))]
    return max(eligible, key=_news2_key) if eligible else None


def check_news2(vitals: list[Vitals]) -> tuple[list[Alert], EarlyWarningScore | None]:
    if not vitals:
        return [], None
    item = news2_item(vitals)
    if item is None:
        return [Alert(
            rule_id="coverage.news2_not_scored", severity=AlertSeverity.INFO, evidence=[v.item_id for v in vitals],
            message="No Vitals item has any of the seven NEWS2 values (respiratory rate, SpO2, oxygen use, systolic "
                    "BP, heart rate, consciousness, temperature), so NEWS2 was not scored.",
        )], None
    parts = news2_parts(item)
    complete = all(p.points is not None for p in parts)
    total = sum(p.points or 0 for p in parts)
    score = EarlyWarningScore(score=total, complete=complete, vitals_item_id=item.item_id, parameters=parts)
    alerts: list[Alert] = []
    scoring = [p for p in parts if p.points]
    detail = ", ".join(f"{_news2_reading(p)} scores {p.points}" for p in scoring)
    label = f"NEWS2 {total}" if complete else f"NEWS2 at least {total}"
    rule: tuple[str, AlertSeverity] | None = None
    if total >= 7:
        rule = ("news2.score_ge_7", _C)
    elif total >= 5:
        rule = ("news2.score_ge_5", _W)
    elif any(p.points == 3 for p in parts):
        rule = ("news2.single_parameter_3", _W)
    if rule:
        alerts.append(Alert(rule_id=rule[0], severity=rule[1], evidence=[item.item_id],
                            message=f"{label} ({detail})"))
    if not complete:
        missing = ", ".join(_NEWS2_NAMES[p.parameter] for p in parts if p.points is None)
        alerts.append(Alert(
            rule_id="coverage.news2_incomplete", severity=AlertSeverity.INFO, evidence=[item.item_id],
            message=f"NEWS2 is a lower bound because the scored Vitals item has no {missing}.",
        ))
    return alerts, score


def _run_legacy(ctx: RunContext, inputs: list, vitals: list[Vitals], version: str) -> NodeResult:
    """synthetic-0.1, unchanged: the vital-sign thresholds and their coverage Alerts, nothing else."""
    alerts = [a for v in vitals for a in check_vitals(v)] + _vitals_coverage(vitals)
    out = Alerts(
        output_id=f"{ctx.id_prefix}-alerts", graph_id=ctx.graph_id, node_id=ctx.node_id, produced_at=ctx.produced_at,
        data_policy=inputs_policy(inputs), cites=[v.item_id for v in vitals], rule_set_version=version, alerts=alerts,
    )
    return NodeResult(outputs=[out])


async def run_red_flag(node: GraphNode, ctx: RunContext, inputs: list,
                       budget: CallBudget | None = None) -> NodeResult | NodeFailure:
    version = node.provider.model_version
    if node.provider.name != PROVIDER_NAME or (version != RULE_SET_VERSION and version not in LEGACY_VERSIONS):
        return NodeFailure(FailureKind.UNSUPPORTED,
                           f"this handler is {PROVIDER_NAME} {RULE_SET_VERSION}, not the graph's Provider")
    vitals = [x for x in inputs if isinstance(x, Vitals)]
    if version == "synthetic-0.1":
        return _run_legacy(ctx, inputs, vitals, version)
    texts = [x for x in inputs if isinstance(x, ClinicalText) and x.kind in red_flag_symptoms.TEXT_KINDS]
    alerts = [a for v in vitals for a in (*check_vitals(v), *check_shock_index(v))]
    alerts += red_flag_symptoms.alerts(texts, level=SYMPTOM_LEVELS[version])
    alerts += _vitals_coverage(vitals)
    early_warning: EarlyWarningScore | None = None
    if version in NEWS2_VERSIONS:
        news2_alerts, early_warning = check_news2(vitals)
        alerts += news2_alerts
    if vitals and _measured(vitals) and all(shock_index(v) is None for v in vitals):
        alerts.append(Alert(
            rule_id="coverage.no_shock_index_pair", severity=AlertSeverity.INFO, evidence=[v.item_id for v in vitals],
            message="No Vitals item has both heart rate and systolic BP, so the shock index was not checked.",
        ))
    if not texts:
        alerts.append(Alert(
            rule_id="coverage.no_intake_text", severity=AlertSeverity.INFO,
            message="No chief complaint or intake conversation reached the Red-flag Node, "
                    "so no symptom rule was checked.",
        ))
    elif not any(red_flag_symptoms.usable(t) for t in texts):
        alerts.append(Alert(
            rule_id="coverage.no_usable_patient_text", severity=AlertSeverity.INFO, evidence=[t.item_id for t in texts],
            message="The intake text has no labelled patient turns the symptom rules can read, "
                    "so no symptom rule was checked. Read the intake.",
        ))
    out = Alerts(
        output_id=f"{ctx.id_prefix}-alerts", graph_id=ctx.graph_id, node_id=ctx.node_id, produced_at=ctx.produced_at,
        data_policy=inputs_policy(inputs), cites=[x.item_id for x in (*vitals, *texts)], rule_set_version=version,
        alerts=alerts, early_warning=early_warning,
    )
    return NodeResult(outputs=[out])
