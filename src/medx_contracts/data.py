"""Patient data items (Table 3.1 input types).

Every item carries event time, availability time and source. Availability time is the
field used for time control: a Snapshot at time T only contains items with
available_at <= T.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import ConfigDict, Field, model_validator

from .common import (
    LOCAL_BY_DEFAULT_SOURCES,
    CodeSystem,
    Contract,
    DataPolicy,
    FileRef,
    ImageFormat,
    MedicationEntry,
    Source,
    SourceKind,
    StaffRole,
    Timestamp,
    TypeName,
    require_discriminator,
)
from .medication_screening import MAX_SCREEN_ROWS
from .outputs import NodeOutput


class DataItemBase(Contract):
    model_config = ConfigDict(json_schema_extra=require_discriminator("data_type"))

    item_id: str = Field(min_length=1)
    patient_id: str = Field(min_length=1)
    encounter_id: str | None = None
    data_type: TypeName
    event_time: Timestamp | None = Field(
        default=None, description="When it happened (e.g. blood drawn). Unknown for some sources."
    )
    available_at: Timestamp = Field(
        description="When it became available to the system (e.g. lab reported). Used for time control."
    )
    source: Source
    data_policy: DataPolicy | None = Field(
        default=None,
        description=(
            "MIMIC/hospital sources are always local_only. Synthetic and Voice Agent items default to "
            "external_allowed. CT-RATE and BraTS default to local_only. Staff entries must set it explicitly."
        ),
    )

    @model_validator(mode="after")
    def _check_times_and_policy(self) -> Any:
        if self.event_time is not None and self.event_time > self.available_at:
            raise ValueError("event_time cannot be after available_at")
        if self.source.restricted:
            if self.data_policy is DataPolicy.EXTERNAL_ALLOWED:
                raise ValueError(f"source {self.source.kind} is restricted; data_policy must be local_only")
            self.data_policy = DataPolicy.LOCAL_ONLY
        elif self.data_policy is None:
            if self.source.open_by_default:
                self.data_policy = DataPolicy.EXTERNAL_ALLOWED
            elif self.source.kind in LOCAL_BY_DEFAULT_SOURCES:
                self.data_policy = DataPolicy.LOCAL_ONLY
            else:
                raise ValueError(f"source {self.source.kind} needs an explicit data_policy")
        return self


# ---------------------------------------------------------------- ClinicalText


class TextKind(StrEnum):
    INTAKE_CONVERSATION = "intake_conversation"
    CHIEF_COMPLAINT = "chief_complaint"
    CLINICAL_NOTE = "clinical_note"
    EXTERNAL_REPORT = "external_report"
    OTHER = "other"


class Speaker(StrEnum):
    PATIENT = "patient"
    AGENT = "agent"
    NURSE = "nurse"
    RELATIVE = "relative"


class Utterance(Contract):
    speaker: Speaker
    text: str
    start_s: float | None = Field(default=None, ge=0)
    end_s: float | None = Field(default=None, ge=0)


class AsrCorrection(Contract):
    """One misheard medicine or test name the Voice Agent corrected before extraction."""

    turn: int = Field(ge=1, description="Patient turn number (1-based, patient turns only).")
    heard: str = Field(min_length=1, max_length=200, description="What the ASR wrote.")
    term: str = Field(min_length=1, max_length=120, description="The term from the Voice Agent's closed list.")


class IntakeFields(Contract):
    """Key fields extracted from the intake conversation (Voice Agent output contract)."""

    chief_complaint: str | None = None
    onset: str | None = Field(default=None, description="Symptom onset / duration as stated.")
    symptoms: list[str] = Field(default_factory=list)
    allergies: list[str] = Field(default_factory=list)
    medications: list[MedicationEntry] = Field(default_factory=list)
    past_history: list[str] = Field(default_factory=list)
    missing_fields: list[str] = Field(
        default_factory=list, description="Fields the agent could not obtain by the end of the conversation."
    )
    asr_corrections: list[AsrCorrection] = Field(
        default_factory=list, max_length=50, exclude_if=lambda value: not value,
        description="Misheard names corrected before extraction. Values built on them are suggestions for staff "
                    "to confirm, not the patient's exact words.",
    )


class ClinicalText(DataItemBase):
    data_type: Literal[TypeName.CLINICAL_TEXT] = TypeName.CLINICAL_TEXT
    kind: TextKind
    language: str = Field(default="th", examples=["th", "en"])
    text: str = Field(
        description="Full text. For conversations, the transcript joined as plain text. The backend refuses a new "
                    "staff text that is empty, has a NUL character or is over 20000 characters (the model reads it "
                    "in an 8192-token context); stored items are read as they are.",
    )
    utterances: list[Utterance] | None = None
    extracted: IntakeFields | None = None


# ---------------------------------------------------------------- Vitals and labs


class Consciousness(StrEnum):
    """ACVPU, as used by NEWS2. Anything other than alert scores 3."""

    ALERT = "alert"
    NEW_CONFUSION = "new_confusion"
    VOICE = "voice"
    PAIN = "pain"
    UNRESPONSIVE = "unresponsive"


class Vitals(DataItemBase):
    data_type: Literal[TypeName.VITALS] = TypeName.VITALS
    heart_rate: float | None = Field(default=None, ge=0, le=400, description="beats/min")
    sbp: float | None = Field(default=None, ge=0, le=400, description="mmHg")
    dbp: float | None = Field(default=None, ge=0, le=300, description="mmHg")
    resp_rate: float | None = Field(default=None, ge=0, le=100, description="breaths/min")
    temp_c: float | None = Field(default=None, ge=20, le=46)
    spo2: float | None = Field(default=None, ge=0, le=100, description="%")
    pain_score: float | None = Field(default=None, ge=0, le=10)
    weight_kg: float | None = Field(default=None, gt=0, le=500)
    height_cm: float | None = Field(default=None, gt=0, le=260)
    supplemental_oxygen: bool | None = Field(
        default=None, exclude_if=lambda value: value is None,
        description="Whether the patient was on supplemental oxygen when SpO2 was measured. Unknown if absent.",
    )
    consciousness: Consciousness | None = Field(
        default=None, exclude_if=lambda value: value is None, description="Level of consciousness (ACVPU).",
    )

    @model_validator(mode="after")
    def _at_least_one(self) -> Vitals:
        measured = (
            self.heart_rate, self.sbp, self.dbp, self.resp_rate, self.temp_c,
            self.spo2, self.pain_score, self.weight_kg, self.height_cm,
            self.supplemental_oxygen, self.consciousness,
        )
        if all(v is None for v in measured):
            raise ValueError("Vitals item has no measurements")
        return self


class LabFlag(StrEnum):
    NORMAL = "normal"
    LOW = "low"
    HIGH = "high"
    CRITICAL = "critical"
    ABNORMAL = "abnormal"


class LabResult(Contract):
    name: str = Field(examples=["Creatinine"])
    code: str | None = None
    code_system: CodeSystem | None = None
    value: float | None = None
    value_text: str | None = Field(default=None, description="For non-numeric results.")
    unit: str | None = None
    ref_low: float | None = None
    ref_high: float | None = None
    flag: LabFlag | None = None
    measured_at: Timestamp | None = None
    reported_at: Timestamp

    @model_validator(mode="after")
    def _has_value(self) -> LabResult:
        if self.value is None and self.value_text is None:
            raise ValueError("LabResult needs value or value_text")
        if self.measured_at is not None and self.measured_at > self.reported_at:
            raise ValueError("measured_at cannot be after reported_at")
        return self


class LabSeries(DataItemBase):
    data_type: Literal[TypeName.LAB_SERIES] = TypeName.LAB_SERIES
    results: list[LabResult] = Field(min_length=1)

    @model_validator(mode="after")
    def _results_available(self) -> LabSeries:
        late = [r.name for r in self.results if r.reported_at > self.available_at]
        if late:
            raise ValueError(f"results reported after the item's available_at: {late}")
        return self


# ---------------------------------------------------------------- Images


class CXRView(StrEnum):
    PA = "PA"
    AP = "AP"
    LATERAL = "LATERAL"
    OTHER = "OTHER"


class _ImageItem(DataItemBase):
    file: FileRef
    format: ImageFormat


class CXRImage(_ImageItem):
    data_type: Literal[TypeName.CXR_IMAGE] = TypeName.CXR_IMAGE
    view: CXRView | None = None
    study_id: str | None = None


class CTVolume(_ImageItem):
    data_type: Literal[TypeName.CT_VOLUME] = TypeName.CT_VOLUME
    body_part: str = Field(default="chest", examples=["chest", "abdomen", "head"])
    n_slices: int | None = Field(default=None, gt=0)
    spacing_mm: tuple[float, float, float] | None = None
    study_id: str | None = None


class MRIVolume(_ImageItem):
    data_type: Literal[TypeName.MRI_VOLUME] = TypeName.MRI_VOLUME
    body_part: str = Field(default="brain")
    sequences: list[str] = Field(default_factory=list, examples=[["T1", "T1ce", "T2", "FLAIR"]])
    study_id: str | None = None


# ---------------------------------------------------------------- Medications


class AllergyStatus(StrEnum):
    PRESENT = "present"
    CONFIRMED_NONE = "confirmed_none"
    UNKNOWN = "unknown"


class AllergySeverity(StrEnum):
    MILD = "mild"
    MODERATE = "moderate"
    SEVERE = "severe"
    LIFE_THREATENING = "life_threatening"
    UNKNOWN = "unknown"


class AllergyDetail(Contract):
    """Optional reaction and severity for one allergen named in the same AllergyHistory."""

    allergen: str = Field(min_length=1, description="Must match one entry in AllergyHistory.allergens.")
    reaction: str | None = Field(default=None, min_length=1, max_length=500, examples=["rash", "anaphylaxis"])
    severity: AllergySeverity | None = None


class AllergyHistory(DataItemBase):
    """Staff's full assessed medication allergy list. event_time dates a retrospective assessment."""

    data_type: Literal[TypeName.ALLERGY_HISTORY] = TypeName.ALLERGY_HISTORY
    status: AllergyStatus
    allergens: list[str] = Field(default_factory=list, description="One recorded product or ingredient name per entry.")
    allergy_details: list[AllergyDetail] = Field(
        default_factory=list, exclude_if=lambda value: not value, description="Optional reaction and severity, one entry per allergen that has them.")

    @model_validator(mode="after")
    def _check_history(self) -> AllergyHistory:
        if self.source.kind is not SourceKind.STAFF_ENTRY:
            raise ValueError("allergy history requires a staff_entry source")
        if (self.status is AllergyStatus.PRESENT) != bool(self.allergens) or any(
            not name.strip() for name in self.allergens
        ):
            raise ValueError("present history requires named allergens; confirmed_none and unknown take no allergens")
        named = set(self.allergens)
        seen: set[str] = set()
        for detail in self.allergy_details:
            if detail.allergen not in named or detail.allergen in seen:
                raise ValueError("allergy details must name each allergen once, and only allergens in this history")
            seen.add(detail.allergen)
        return self


class MedicationListKind(StrEnum):
    PRIOR = "prior"
    """Home / pre-arrival medication list (e.g. MIMIC-IV-ED medrecon)."""
    PATIENT_REPORTED = "patient_reported"
    """Medications the patient mentioned to the Voice Agent."""
    NEW_ORDER = "new_order"
    """New doctor orders. Their arrival triggers the Pharma Agent (T3)."""
    DISPENSED = "dispensed"
    """Already given / dispensed (e.g. pyxis). Context only."""


class MedicationList(DataItemBase):
    data_type: Literal[TypeName.MEDICATION_LIST] = TypeName.MEDICATION_LIST
    list_kind: MedicationListKind
    entries: list[MedicationEntry] = Field(default_factory=list)
    ordered_by: str | None = Field(default=None, description="Staff id, for new_order lists.")
    supersedes_item_id: str | None = Field(
        default=None, min_length=1, exclude_if=lambda value: value is None,
        description="Earlier new-order list that this list replaces in the same patient encounter.",
    )

    @model_validator(mode="after")
    def _check_supersession(self) -> MedicationList:
        if self.supersedes_item_id is not None:
            if self.list_kind is not MedicationListKind.NEW_ORDER:
                raise ValueError("only a new-order list can replace an earlier order")
            if self.supersedes_item_id == self.item_id:
                raise ValueError("a medication list cannot replace itself")
        return self


class HomeMedicationUse(StrEnum):
    TAKING = "taking"
    ON_HOLD = "on_hold"
    STOPPED = "stopped"
    UNSURE = "unsure"


class HomeMedicationDecision(Contract):
    medication: MedicationEntry
    current_use: HomeMedicationUse
    expected_order: bool = Field(default=False, description="The documented plan for this encounter calls for an order.")

    @model_validator(mode="after")
    def _expected_order_is_current(self) -> HomeMedicationDecision:
        if self.expected_order and self.current_use is not HomeMedicationUse.TAKING:
            raise ValueError("expected_order is only for a home medicine confirmed as taking")
        return self


class HomeMedicationReview(DataItemBase):
    """Staff's complete reviewed home-medication list for this encounter."""

    data_type: Literal[TypeName.HOME_MEDICATION_REVIEW] = TypeName.HOME_MEDICATION_REVIEW
    entries: list[HomeMedicationDecision] = Field(max_length=MAX_SCREEN_ROWS)

    @model_validator(mode="after")
    def _check_source(self) -> HomeMedicationReview:
        if self.source.kind is not SourceKind.STAFF_ENTRY:
            raise ValueError("home medication review requires a staff_entry source")
        return self


# ---------------------------------------------------------------- Diagnosis


class DiagnosisEntry(Contract):
    text: str = Field(min_length=1, max_length=500, description="The diagnosis as the doctor wrote it.")
    icd10: str | None = Field(
        default=None, pattern=r"^[A-Z][0-9]{2}(\.[0-9A-Z]{1,4})?$", exclude_if=lambda value: value is None,
        examples=["J06.9"],
    )
    primary: bool = False


class EncounterDiagnosis(DataItemBase):
    """The doctor's diagnosis for one encounter. A newer item for the same encounter replaces it; older ones stay.

    A person records it. No Case Graph node reads it, and no model suggests it."""

    data_type: Literal[TypeName.ENCOUNTER_DIAGNOSIS] = TypeName.ENCOUNTER_DIAGNOSIS
    diagnoses: list[DiagnosisEntry] = Field(min_length=1, max_length=20)
    recorded_by: str | None = Field(
        default=None, exclude_if=lambda value: value is None,
        description="Staff ID of the doctor who recorded it. The backend sets it from the signed-in user.",
    )

    @model_validator(mode="after")
    def _check(self) -> EncounterDiagnosis:
        if self.source.kind is not SourceKind.STAFF_ENTRY:
            raise ValueError("an encounter diagnosis requires a staff_entry source")
        if self.encounter_id is None:
            raise ValueError("an encounter diagnosis needs an encounter_id")
        if sum(entry.primary for entry in self.diagnoses) != 1:
            raise ValueError("exactly one diagnosis must be primary")
        return self


# ---------------------------------------------------------------- Confirmed results


class Decision(StrEnum):
    CONFIRM = "confirm"
    EDIT = "edit"
    REJECT = "reject"


class OutputReview(Contract):
    """Staff decision on ONE output shown at a checkpoint (e.g. the summary, or the department suggestion)."""

    output_id: str = Field(description="The output that was shown to staff.")
    output_type: TypeName
    decision: Decision
    final_output: NodeOutput | None = Field(
        default=None,
        description=(
            "confirm: the original output. edit: the edited copy (new output_id, same output_type). reject: None."
        ),
    )

    @model_validator(mode="after")
    def _payload(self) -> OutputReview:
        out = self.final_output
        if self.decision is Decision.REJECT:
            if out is not None:
                raise ValueError("a rejected output has no final_output")
            return self
        if out is None:
            raise ValueError(f"decision {self.decision} needs final_output")
        if out.output_type != self.output_type:
            raise ValueError(f"final_output is {out.output_type}, but the reviewed output is {self.output_type}")
        if self.decision is Decision.CONFIRM and out.output_id != self.output_id:
            raise ValueError("confirm keeps the original output: final_output.output_id must equal output_id")
        if self.decision is Decision.EDIT and out.output_id == self.output_id:
            raise ValueError("an edit is a new output: give it a new output_id (originals are never changed)")
        return self


class ConfirmedResult(DataItemBase):
    """Everything one staff member decided at one Human Checkpoint, saved back as new patient data.

    One review per output shown (summary, suggestion, medication issues...). The Backend
    only accepts it when every output shown at the checkpoint has a review, and sets
    actor, time and data_policy itself (data_policy = most restrictive of the reviewed
    outputs, rejections included).
    """

    data_type: Literal[TypeName.CONFIRMED_RESULT] = TypeName.CONFIRMED_RESULT
    graph_id: str
    checkpoint_node_id: str
    actor_id: str
    actor_role: StaffRole
    reviews: list[OutputReview] = Field(min_length=1)
    comment: str | None = None

    @model_validator(mode="after")
    def _reviews(self) -> ConfirmedResult:
        if self.source.kind is not SourceKind.HUMAN_CHECKPOINT:
            raise ValueError("ConfirmedResult source.kind must be human_checkpoint")
        ids = [r.output_id for r in self.reviews]
        if len(ids) != len(set(ids)):
            raise ValueError("each output can only be reviewed once per decision")
        for r in self.reviews:
            out = r.final_output
            if out is None:
                continue
            # out.graph_id may be an earlier graph: Regenerate reuses unchanged outputs from the cache.
            if out.produced_at > self.available_at:
                raise ValueError(f"{out.output_id} was produced after the confirmation's available_at")
            if out.data_policy is DataPolicy.LOCAL_ONLY and self.data_policy is not DataPolicy.LOCAL_ONLY:
                raise ValueError(f"{out.output_id} is local_only, so the confirmation must be local_only too")
        return self

    def accepted(self) -> list:
        """Outputs staff accepted (confirmed or edited). These are what later graphs may use."""
        return [r.final_output for r in self.reviews if r.final_output is not None]


PatientDataItem = Annotated[
    ClinicalText | Vitals | LabSeries | CXRImage | CTVolume | MRIVolume
    | MedicationList | AllergyHistory | HomeMedicationReview | ConfirmedResult | EncounterDiagnosis,
    Field(discriminator="data_type"),
]

NewDataItem = Annotated[
    ClinicalText | Vitals | LabSeries | CXRImage | CTVolume | MRIVolume
    | MedicationList | AllergyHistory | HomeMedicationReview | EncounterDiagnosis,
    Field(discriminator="data_type"),
]
"""What clients may POST as new data. ConfirmedResult is only created through a checkpoint decision."""
