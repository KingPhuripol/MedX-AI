"""Reader: Vitals & Labs with the Rules Provider (S1-R74).

Turns structured Vitals and LabSeries items into Findings without a model. A value outside
its reference range becomes a present Finding; `read_types` lists exactly the data types of
the items the node received, because Reasoning abstention depends on it (DESIGN.md C2, C6).

SYNTHETIC REFERENCE RANGES, NOT CLINICALLY VALIDATED. Vitals use VITAL_RANGES. Labs use the
item's own flag or reference range first; a result with neither falls back to LAB_RANGES
(`lab_ranges synthetic-0.1`, a few common adult labs, matched by name and unit), and a result that
matches nothing is listed in the summary, marked "not checked". RULES_VERSION names the logic
(LOGIC_VERSION) and both tables; it must equal the Provider's model_version, so it lands in the
CacheKey. Bump LOGIC_VERSION with any change to the rules, and LAB_RANGES_VERSION with any change to
LAB_RANGES.
"""

from __future__ import annotations

from medx_contracts.common import TypeName
from medx_contracts.data import LabFlag, LabResult, LabSeries, Vitals
from medx_contracts.graph import GraphNode
from medx_contracts.model_io import RunContext, inputs_policy
from medx_contracts.outputs import Finding, Findings

from ..ports import CallBudget, FailureKind, NodeFailure, NodeResult

PROVIDER_NAME = "rules:vitals"
LOGIC_VERSION = "3"
"""1: vitals table and the item's own lab ranges. 2: adds the LAB_RANGES fallback. 3: unit spellings
(µL, μL, uL) match, and unchecked results are marked."""
LAB_RANGES_VERSION = "synthetic-0.1"
RULES_VERSION = f"logic-{LOGIC_VERSION}+labs-{LAB_RANGES_VERSION}"

# field -> (label, unit, low, high); None means no limit on that side.
VITAL_RANGES: dict[str, tuple[str, str, float | None, float | None]] = {
    "heart_rate": ("heart rate", "/min", 60, 100),
    "sbp": ("systolic BP", " mmHg", 90, 140),
    "dbp": ("diastolic BP", " mmHg", 60, 90),
    "resp_rate": ("respiratory rate", "/min", 12, 20),
    "temp_c": ("temperature", " C", 36.0, 37.9),
    "spo2": ("SpO2", "%", 95, None),
}
# lower-case lab name -> (unit, low, high). Used only when a result has no flag and no reference range.
LAB_RANGES: dict[str, tuple[str, float, float]] = {
    "wbc": ("10^3/uL", 4.0, 11.0),
    "hemoglobin": ("g/dL", 12.0, 17.0),
    "platelets": ("10^3/uL", 150, 400),
    "sodium": ("mmol/L", 135, 145),
    "potassium": ("mmol/L", 3.5, 5.0),
    "creatinine": ("mg/dL", 0.6, 1.2),
    "bun": ("mg/dL", 7, 20),
    "glucose": ("mg/dL", 70, 140),
    "crp": ("mg/L", 0, 5),
    "lactate": ("mmol/L", 0.5, 2.0),
}
_LAB_ALIASES = {"hb": "hemoglobin", "hgb": "hemoglobin", "plt": "platelets", "na": "sodium", "k": "potassium",
                "cr": "creatinine", "glu": "glucose"}

_SHORT = {"heart_rate": "HR", "sbp": "SBP", "dbp": "DBP", "resp_rate": "RR", "temp_c": "T", "spo2": "SpO2"}


def vital_findings(item: Vitals) -> tuple[list[Finding], str, int]:
    """(findings, summary line, number of values checked against a range)."""
    findings: list[Finding] = []
    measured: list[str] = []
    for field, (label, unit, low, high) in VITAL_RANGES.items():
        value = getattr(item, field)
        if value is None:
            continue
        measured.append(f"{_SHORT[field]} {value:g}{unit}")
        side = "low" if low is not None and value < low else "high" if high is not None and value > high else None
        if side:
            ref = f"{low:g}" if high is None else f"{low:g}-{high:g}" if low is not None else f"<= {high:g}"
            findings.append(Finding(label=f"{side} {label}", detail=f"{value:g}{unit} (reference {ref})",
                                    evidence=[item.item_id]))
    line = f"Vitals [{item.item_id}]: " + (", ".join(measured) or "no routine vital signs") + "."
    return findings, line, len(measured)


def _unit(text: str) -> str:
    return text.strip().lower().replace("µ", "u").replace("μ", "u").replace(" ", "").replace("x10", "10")


def lab_range(r: LabResult) -> tuple[float | None, float | None, bool] | None:
    """(low, high, from_table) to check a numeric result against, or None if it has none.

    The item's own range wins; LAB_RANGES only fills in when the result has no flag and no range,
    and only when its unit matches the table's."""
    if r.value is None or r.flag is not None:
        return None
    if r.ref_low is not None or r.ref_high is not None:
        return r.ref_low, r.ref_high, False
    name = r.name.strip().lower()
    row = LAB_RANGES.get(_LAB_ALIASES.get(name, name))
    if row is not None and r.unit and _unit(r.unit) == _unit(row[0]):
        return row[1], row[2], True
    return None


def _lab_side(r: LabResult) -> str | None:
    if r.flag in (LabFlag.HIGH, LabFlag.LOW, LabFlag.CRITICAL, LabFlag.ABNORMAL):
        return r.flag.value
    rng = lab_range(r)
    if rng is not None:
        low, high, _ = rng
        if low is not None and r.value < low:
            return "low"
        if high is not None and r.value > high:
            return "high"
    return None


def lab_findings(item: LabSeries) -> tuple[list[Finding], str, int]:
    """(findings, summary line, number of results with a flag or a reference range to check)."""
    findings: list[Finding] = []
    parts: list[str] = []
    checked = 0
    for r in item.results:
        rng = lab_range(r)
        if r.flag is not None or rng is not None:
            checked += 1
        shown = f"{r.value:g}" if r.value is not None else r.value_text
        unit = f" {r.unit}" if r.unit else ""
        side = _lab_side(r)
        unchecked = r.value is not None and r.flag is None and rng is None
        parts.append(f"{r.name} {shown}{unit}" + (f" ({side})" if side else " (not checked)" if unchecked else ""))
        if side:
            if rng is not None and rng[2]:
                ref = f" (synthetic reference {rng[0]:g}-{rng[1]:g}, {LAB_RANGES_VERSION})"
            elif r.ref_low is not None and r.ref_high is not None:
                ref = f" (reference {r.ref_low:g}-{r.ref_high:g})"
            else:
                ref = ""
            findings.append(Finding(label=f"{side} {r.name}", detail=f"{shown}{unit}{ref}", code=r.code,
                                    evidence=[item.item_id]))
    return findings, f"Labs [{item.item_id}]: " + ", ".join(parts) + ".", checked


async def run_vitals_labs(node: GraphNode, ctx: RunContext, inputs: list,
                          budget: CallBudget | None = None) -> NodeResult | NodeFailure:
    if (node.provider.name, node.provider.model_version) != (PROVIDER_NAME, RULES_VERSION):
        return NodeFailure(FailureKind.UNSUPPORTED,
                           f"this handler is {PROVIDER_NAME} {RULES_VERSION}, not the graph's Provider")
    items = [x for x in inputs if isinstance(x, Vitals | LabSeries)]
    if not items:
        return NodeFailure(FailureKind.INVALID_INPUT, "no Vitals or LabSeries items reached the Reader")
    findings: list[Finding] = []
    lines: list[str] = []
    checked = 0
    for item in items:
        f, line, n = vital_findings(item) if isinstance(item, Vitals) else lab_findings(item)
        findings += f
        lines.append(line)
        checked += n
    if findings:
        lines.append(f"{len(findings)} value(s) outside the reference range.")
    elif checked:
        lines.append(f"All {checked} checked value(s) in range.")
    else:
        lines.append("No value with a reference range was measured, so nothing was checked.")
    out = Findings(
        output_id=f"{ctx.id_prefix}-findings", graph_id=ctx.graph_id, node_id=ctx.node_id,
        produced_at=ctx.produced_at, data_policy=inputs_policy(inputs), cites=[i.item_id for i in items],
        read_types=sorted({TypeName(i.data_type) for i in items}), summary=" ".join(lines), findings=findings,
    )
    return NodeResult(outputs=[out])
