"""What one run (Case Graph or Single-Prompt) produced for one patient: only the facts the metrics need."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from medx_contracts.outputs import Alerts, MedicationIssues

from .cases import normalise_label


@dataclass
class PatientOutcome:
    patient_id: str
    department: str | None = None
    """T1 answer (normalised code). None when the system abstained or the stage failed."""
    abstained: bool = False
    """T1 ended in an Abstention (by rule or by the model)."""
    t1_failed: bool = False
    """T1 produced neither a department nor an Abstention (a node failed, or the graph did not compile)."""
    red_flags: list[str] | None = None
    """Non-coverage Red-flag rule ids that fired. None when nothing came back."""
    issues: list[str] | None = None
    """T3 MedicationIssue types. None when T3 was not run or failed."""
    t3_failed: bool = False
    model_calls: int = 0
    """Gateway calls made for this patient (repair calls included; a cache hit makes none)."""
    wall_s: float = 0.0
    failures: list[str] = field(default_factory=list)
    """Short, patient-free reasons for each failed stage or node."""
    replay: dict[str, int] | None = None
    """Case Graph only: graphs replayed, how many made zero calls, how many reproduced their outputs exactly."""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def red_flag_ids(alerts: Alerts | None) -> list[str] | None:
    """Rule ids of the Alerts that are findings. `coverage.*` Alerts say what was not checked, so they are not flags."""
    if alerts is None:
        return None
    return sorted({normalise_label(a.rule_id) for a in alerts.alerts if not a.rule_id.startswith("coverage.")})


def issue_types(issues: MedicationIssues | None) -> list[str] | None:
    return None if issues is None else sorted(i.issue_type.value for i in issues.issues)
