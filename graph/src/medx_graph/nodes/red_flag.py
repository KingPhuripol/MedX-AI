"""Red-flag Node rules on raw measured Vitals (S1-R74).

SYNTHETIC THRESHOLDS, NOT CLINICALLY VALIDATED. They exist so the demo and the tests have a
working Red-flag Node. The real rule content is proposal question D8/D16 and needs the
clinical advisor's sign-off before any use beyond synthetic data.

Rule set version RULE_SET_VERSION goes into Alerts.rule_set_version and must equal the
Provider's model_version, so it lands in the CacheKey.

v0.1 reads only the raw Vitals items the node gets directly. The Compiler and Executor give it
only deterministic inputs (raw vitals, rules Readers), never model Reader Findings, so a stalled
model never delays the Alerts. Symptom rules on model-extracted text wait for the team to
approve them, so this rule set does not cover symptoms such as chest pain.

Coverage Alerts (INFO) say when no rule could be checked: no Vitals item at all, or Vitals items
with none of the values the rules read (e.g. weight only).
"""

from __future__ import annotations

import operator
from dataclasses import dataclass

from medx_contracts.data import Vitals
from medx_contracts.graph import GraphNode
from medx_contracts.model_io import RunContext, inputs_policy
from medx_contracts.outputs import Alert, Alerts, AlertSeverity

from ..ports import CallBudget, FailureKind, NodeFailure, NodeResult

PROVIDER_NAME = "rules:redflag"
RULE_SET_VERSION = "synthetic-0.1"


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


async def run_red_flag(node: GraphNode, ctx: RunContext, inputs: list,
                       budget: CallBudget | None = None) -> NodeResult | NodeFailure:
    if (node.provider.name, node.provider.model_version) != (PROVIDER_NAME, RULE_SET_VERSION):
        return NodeFailure(FailureKind.UNSUPPORTED,
                           f"this handler is {PROVIDER_NAME} {RULE_SET_VERSION}, not the graph's Provider")
    vitals = [x for x in inputs if isinstance(x, Vitals)]
    alerts = [a for v in vitals for a in check_vitals(v)]
    if not vitals:
        alerts.append(Alert(
            rule_id="coverage.no_vitals", severity=AlertSeverity.INFO,
            message="No vital signs reached the Red-flag Node, so no vital-sign rule was checked.",
        ))
    elif not any(getattr(v, f) is not None for v in vitals for f in RULE_FIELDS):
        alerts.append(Alert(
            rule_id="coverage.no_measured_vitals", severity=AlertSeverity.INFO, evidence=[v.item_id for v in vitals],
            message="The Vitals items have none of the measured vital signs the rules check "
                    "(SpO2, BP, heart rate, respiratory rate, temperature), so no measured vital was evaluated.",
        ))
    out = Alerts(
        output_id=f"{ctx.id_prefix}-alerts", graph_id=ctx.graph_id, node_id=ctx.node_id, produced_at=ctx.produced_at,
        data_policy=inputs_policy(inputs), cites=[v.item_id for v in vitals], rule_set_version=RULE_SET_VERSION,
        alerts=alerts,
    )
    return NodeResult(outputs=[out])
