"""Node output types (Table 3.1 outputs + Abstention).

Every output says which data it used (`cites`), so the Dashboard can show the trace
and the Output Store can answer "where did this come from".
"""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Literal

from pydantic import ConfigDict, Field, model_validator

from .common import Contract, DataPolicy, MedicationEntry, Timestamp, TypeName, most_restrictive, require_discriminator
from .medication_screening import FestScreeningReport


class OutputBase(Contract):
    model_config = ConfigDict(json_schema_extra=require_discriminator("output_type"))

    output_id: str = Field(min_length=1)
    output_type: TypeName
    graph_id: str = Field(min_length=1)
    node_id: str = Field(min_length=1)
    produced_at: Timestamp
    cites: list[str] = Field(
        default_factory=list,
        description="item_ids and/or output_ids the model says it used (shown to staff as the trace).",
    )
    data_policy: DataPolicy = Field(
        description=(
            "Set by the Executor to most_restrictive() of the node's ACTUAL inputs (every item and upstream "
            "output it received), never from `cites`, which is model-chosen and may be incomplete."
        ),
    )


# ---------------------------------------------------------------- Readers


class FindingStatus(StrEnum):
    PRESENT = "present"
    ABSENT = "absent"
    UNCERTAIN = "uncertain"


class Finding(Contract):
    label: str = Field(examples=["chest pain", "pleural effusion", "penicillin allergy"])
    status: FindingStatus = FindingStatus.PRESENT
    detail: str | None = None
    code: str | None = Field(default=None, description="Optional standard code (e.g. SNOMED, RadLex).")
    evidence: list[str] = Field(default_factory=list, description="item_ids supporting this finding.")


class Findings(OutputBase):
    """Structured text from a Reader. Any Provider can consume it."""

    output_type: Literal[TypeName.FINDINGS] = TypeName.FINDINGS
    read_types: list[TypeName] = Field(
        min_length=1, description="Data types the Reader read, e.g. [Vitals, LabSeries]. Used for abstention rules."
    )
    summary: str
    findings: list[Finding] = Field(default_factory=list)
    medications: list[MedicationEntry] = Field(
        default_factory=list, description="Medications mentioned (Reader: Text), used by the Pharma Agent."
    )
    allergies: list[str] = Field(default_factory=list)


class ImageTokens(OutputBase):
    """Handle to image embeddings from the project's own Encoder.

    Only a Reasoning Node running the project's own model may consume this.
    The tensor itself stays in local storage; this object only points to it.
    """

    output_type: Literal[TypeName.IMAGE_TOKENS] = TypeName.IMAGE_TOKENS
    source_item_id: str
    read_type: Literal[TypeName.CXR_IMAGE, TypeName.CT_VOLUME, TypeName.MRI_VOLUME] = Field(
        description="Data type of source_item_id."
    )
    encoder: str = Field(examples=["medsiglip-448", "ct-clip-connector-v0"])
    encoder_version: str
    n_tokens: int = Field(gt=0)
    tensor_uri: str
    tensor_sha256: str = Field(pattern=r"^[0-9a-f]{64}$", description="Content identity of the stored tensor.")

    @model_validator(mode="after")
    def _always_local(self) -> ImageTokens:
        if self.data_policy is not DataPolicy.LOCAL_ONLY:
            raise ValueError("ImageTokens are internal to the project's model and must be local_only")
        return self


# ---------------------------------------------------------------- Red-flag


class AlertSeverity(StrEnum):
    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"


class Alert(Contract):
    rule_id: str = Field(examples=["vitals.spo2_lt_90"])
    severity: AlertSeverity
    message: str
    evidence: list[str] = Field(default_factory=list)


class News2Parameter(StrEnum):
    RESP_RATE = "resp_rate"
    SPO2 = "spo2"
    SUPPLEMENTAL_OXYGEN = "supplemental_oxygen"
    SBP = "sbp"
    HEART_RATE = "heart_rate"
    CONSCIOUSNESS = "consciousness"
    TEMP_C = "temp_c"


class EarlyWarningPart(Contract):
    parameter: News2Parameter
    value: str | None = Field(default=None, description="The recorded value as scored, or absent if not recorded.")
    points: int | None = Field(default=None, ge=0, le=3, description="Absent when the value was not recorded.")


class EarlyWarningScore(Contract):
    """NEWS2 (SpO2 scale 1) from one Vitals item. With parameters missing, `score` is a lower bound."""

    scale: Literal["NEWS2"] = "NEWS2"
    score: int = Field(ge=0, le=20)
    complete: bool = Field(description="All seven parameters were recorded in the scored item.")
    vitals_item_id: str
    parameters: list[EarlyWarningPart] = Field(min_length=7, max_length=7)

    @model_validator(mode="after")
    def _check(self) -> EarlyWarningScore:
        if [part.parameter for part in self.parameters] != list(News2Parameter):
            raise ValueError("parameters must list each NEWS2 parameter once, in order")
        if any((part.points is None) != (part.value is None) for part in self.parameters):
            raise ValueError("a parameter has points exactly when it has a value")
        if self.score != sum(part.points or 0 for part in self.parameters):
            raise ValueError("score must be the sum of the parameter points")
        if self.complete != all(part.points is not None for part in self.parameters):
            raise ValueError("complete must say whether every parameter was scored")
        return self


class Alerts(OutputBase):
    """Red-flag Node output. An empty list means 'no rule fired', which is still recorded."""

    output_type: Literal[TypeName.ALERTS] = TypeName.ALERTS
    rule_set_version: str
    alerts: list[Alert] = Field(default_factory=list)
    early_warning: EarlyWarningScore | None = Field(
        default=None, exclude_if=lambda value: value is None,
        description="NEWS2 from the newest Vitals item with a NEWS2 value, from rule set synthetic-0.5 on.",
    )


# ---------------------------------------------------------------- Pharma Agent


class MedicationIssueType(StrEnum):
    """Discrepancy types from the reconciliation rules. FEST results carry their own source and coverage."""

    DUPLICATE_THERAPY = "duplicate_therapy"
    DOSE_MISMATCH = "dose_mismatch"
    FREQUENCY_MISMATCH = "frequency_mismatch"
    OMISSION = "omission"
    ALLERGY_CONFLICT = "allergy_conflict"
    NOT_CHECKED = "not_checked"


class MedicationIssue(Contract):
    issue_type: MedicationIssueType
    rule_id: str
    drugs: list[MedicationEntry] = Field(min_length=1)
    conflicting_sources: list[str] = Field(default_factory=list, description="Input item or Findings output IDs.")
    explanation: str | None = Field(default=None, description="Model-phrased explanation for the pharmacist.")


class MedicationIssues(OutputBase):
    output_type: Literal[TypeName.MEDICATION_ISSUES] = TypeName.MEDICATION_ISSUES
    issues: list[MedicationIssue] = Field(default_factory=list)
    fest_screening: FestScreeningReport | None = Field(default=None, exclude_if=lambda value: value is None)


# ---------------------------------------------------------------- Reasoning


class _ReasoningOutput(OutputBase):
    @model_validator(mode="after")
    def _must_cite(self):
        if not self.cites:
            raise ValueError(f"{self.output_type} must cite the data it is based on")
        return self


class CaseSummary(_ReasoningOutput):
    output_type: Literal[TypeName.CASE_SUMMARY] = TypeName.CASE_SUMMARY
    summary: str
    key_points: list[str] = Field(default_factory=list)


class DepartmentSuggestion(_ReasoningOutput):
    """T1: suggested department, confirmed by the nurse."""

    output_type: Literal[TypeName.DEPARTMENT_SUGGESTION] = TypeName.DEPARTMENT_SUGGESTION
    department: str = Field(description="Department code from the team's department table (proposal open question D9; contract decision C8).")
    rationale: str
    alternatives: list[str] = Field(default_factory=list)


class CareSuggestion(_ReasoningOutput):
    """T2: suggestions for the doctor, with the data used and the data still missing."""

    output_type: Literal[TypeName.CARE_SUGGESTION] = TypeName.CARE_SUGGESTION
    suggested_tests: list[str] = Field(default_factory=list)
    data_to_collect: list[str] = Field(default_factory=list)
    initial_care: list[str] = Field(default_factory=list)
    rationale: str
    missing_data: list[str] = Field(default_factory=list)


class Abstention(OutputBase):
    """The node declined to conclude because required data was missing (rule-based, not a confidence score)."""

    output_type: Literal[TypeName.ABSTENTION] = TypeName.ABSTENTION
    reason: str
    missing_data: list[str] = Field(min_length=1, description="TypeNames or field names that were missing.")


NodeOutput = Annotated[
    Findings | ImageTokens | Alerts | MedicationIssues | CaseSummary | DepartmentSuggestion | CareSuggestion | Abstention,
    Field(discriminator="output_type"),
]


def read_types_of(inputs: list) -> set[TypeName]:
    """Data types behind a node's Reader inputs (for TASK_REQUIREMENTS / missing_for_task)."""
    types: set[TypeName] = set()
    for x in inputs:
        if isinstance(x, Findings):
            types.update(x.read_types)
        elif isinstance(x, ImageTokens):
            types.add(x.read_type)
    return types


def check_output(output: OutputBase, inputs: list) -> list[str]:
    """What the Executor must check before storing a node's output (empty list = OK).

    `inputs` = everything the node actually received: Snapshot items and upstream outputs.
    1. Every id in `cites` must be one of those inputs (no invented or foreign citations).
    2. data_policy must be at least as strict as the strictest input. The Executor sets it
       from the inputs, never from `cites`, which the model chooses and may leave incomplete.
    3. Reader metadata (Findings.read_types, ImageTokens.read_type) must match the data
       items the node actually read, because it decides when Reasoning abstains (C2).
    """
    problems: list[str] = []
    known = {getattr(x, "item_id", None) or getattr(x, "output_id", None) for x in inputs}
    unknown = [c for c in output.cites if c not in known]
    if unknown:
        problems.append(f"{output.output_id} cites ids that were not among its inputs: {unknown}")
    policies = [x.data_policy for x in inputs if getattr(x, "data_policy", None) is not None]
    if policies and most_restrictive(policies) is DataPolicy.LOCAL_ONLY and output.data_policy is not DataPolicy.LOCAL_ONLY:
        problems.append(f"{output.output_id} used local_only inputs, so it must be local_only")
    item_types = {getattr(x, "item_id", None): x.data_type for x in inputs if hasattr(x, "item_id")}
    if isinstance(output, Findings) and item_types:
        claimed = set(output.read_types) - set(item_types.values())
        if claimed:
            problems.append(f"{output.output_id} claims read_types it never received: {sorted(claimed)}")
    if isinstance(output, ImageTokens) and item_types.get(output.source_item_id) != output.read_type:
        problems.append(f"{output.output_id}: source_item_id must be an input item of type {output.read_type}")
    return problems
