"""The case file: one patient per JSONL line, with the Snapshot's items and the gold labels.

Items use the contract's data types (`medx_contracts.data.PatientDataItem`), so a case file is checked
the same way the backend checks its own data. See evaluation/README.md for a full example line.
"""

from __future__ import annotations

import json
from pathlib import Path

from medx_contracts.common import Contract, Timestamp
from medx_contracts.data import PatientDataItem
from medx_contracts.outputs import MedicationIssueType
from medx_contracts.snapshot import Snapshot
from pydantic import Field, ValidationError, model_validator


def normalise_label(text: str) -> str:
    """Department codes and flag ids compare case-insensitively, with spaces and hyphens as underscores."""
    return text.strip().lower().replace(" ", "_").replace("-", "_")


class Gold(Contract):
    """What the system should say about one patient. A stage with no label is not scored for this patient."""

    departments: list[str] = Field(
        default_factory=list,
        description="T1: accepted department codes. The first is the main one (it names the class in macro-F1); "
                    "any listed code counts as correct. Empty means T1 is not labelled (unless `abstain`).",
    )
    abstain: bool = Field(
        default=False, description="T1: the system should abstain (rule or model). Then `departments` stays empty.",
    )
    red_flags: list[str] | None = Field(
        default=None,
        description="Red-flag rule ids that should fire (for example `vitals.spo2_lt_90`), `coverage.*` ids excluded. "
                    "`[]` means no flag is expected; None means Red-flag is not labelled.",
    )
    medication_issues: list[MedicationIssueType] | None = Field(
        default=None,
        description="T3: the issue types the Pharma Agent should raise, one entry per issue. `[]` means none is "
                    "expected; None means T3 is not labelled. `not_checked` is coverage, not a finding, and is "
                    "never scored.",
    )

    @model_validator(mode="after")
    def _check(self) -> Gold:
        self.departments = [normalise_label(d) for d in self.departments]
        if self.red_flags is not None:
            self.red_flags = sorted({normalise_label(f) for f in self.red_flags})
        if self.abstain and self.departments:
            raise ValueError("a case that expects Abstention has no gold department")
        if not (self.t1_labelled or self.red_flags is not None or self.medication_issues is not None):
            raise ValueError("gold labels nothing: give departments, abstain, red_flags or medication_issues")
        return self

    @property
    def t1_labelled(self) -> bool:
        return bool(self.departments) or self.abstain


class EvalCase(Contract):
    """One patient: the Snapshot's items, when to assess them, and the gold labels."""

    patient_id: str = Field(min_length=1)
    encounter_id: str = Field(
        min_length=1, description="The visit assessed. Required: the Output Store cache and Replay stay inside one.")
    assessment_time: Timestamp
    items: list[PatientDataItem]
    gold: Gold

    @model_validator(mode="after")
    def _snapshot_is_valid(self) -> EvalCase:
        self.snapshot()  # raises for another patient's item, a duplicate id or an item after assessment_time
        return self

    def snapshot(self) -> Snapshot:
        return Snapshot(patient_id=self.patient_id, encounter_id=self.encounter_id,
                        assessment_time=self.assessment_time, items=self.items)


def load_cases(path: Path | str, limit: int | None = None) -> list[EvalCase]:
    """Read a JSONL case file. Blank lines are skipped. Raises ValueError naming the line of the first bad case.

    `limit` keeps the first N cases (file order), so a limited run is repeatable.
    """
    cases: list[EvalCase] = []
    seen: set[str] = set()
    with Path(path).open(encoding="utf-8") as f:
        for number, line in enumerate(f, 1):
            if not line.strip():
                continue
            if limit is not None and len(cases) >= limit:
                break
            try:
                case = EvalCase.model_validate(json.loads(line))
            except (json.JSONDecodeError, ValidationError) as e:
                raise ValueError(f"{path}:{number}: {e}") from e
            if case.patient_id in seen:
                raise ValueError(f"{path}:{number}: patient_id {case.patient_id!r} appears twice (one line per patient)")
            seen.add(case.patient_id)
            cases.append(case)
    if not cases:
        raise ValueError(f"{path}: no cases")
    return cases
