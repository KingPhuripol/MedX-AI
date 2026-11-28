"""Building blocks shared by data items, node outputs and the API.

Source of truth: ReportProposal/docs/03-case-graph-data-types.md and
07-model-gateway-and-providers.md (proposal v9.6, sections 3.2.1 and 1.3.4).
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import UTC, datetime
from enum import Enum, StrEnum
from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

CONTRACT_VERSION = "1.12.0"

Timestamp = AwareDatetime
"""All times must carry a timezone. Naive datetimes are rejected."""


class Contract(BaseModel):
    """Base for every contract model: unknown fields are an error, not silently dropped."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)


class TypeName(StrEnum):
    """Every type that can flow along a Case Graph edge (Table 3.1), plus patient records that no node reads.

    EncounterDiagnosis is such a record: the doctor's own diagnosis, kept out of every graph input."""

    # Patient data items (inputs)
    CLINICAL_TEXT = "ClinicalText"
    VITALS = "Vitals"
    LAB_SERIES = "LabSeries"
    CXR_IMAGE = "CXRImage"
    CT_VOLUME = "CTVolume"
    MRI_VOLUME = "MRIVolume"
    ALLERGY_HISTORY = "AllergyHistory"
    MEDICATION_LIST = "MedicationList"
    HOME_MEDICATION_REVIEW = "HomeMedicationReview"
    CONFIRMED_RESULT = "ConfirmedResult"
    ENCOUNTER_DIAGNOSIS = "EncounterDiagnosis"

    # Node outputs
    FINDINGS = "Findings"
    IMAGE_TOKENS = "ImageTokens"
    ALERTS = "Alerts"
    MEDICATION_ISSUES = "MedicationIssues"
    CASE_SUMMARY = "CaseSummary"
    DEPARTMENT_SUGGESTION = "DepartmentSuggestion"
    CARE_SUGGESTION = "CareSuggestion"
    ABSTENTION = "Abstention"


DATA_ITEM_TYPES: frozenset[TypeName] = frozenset(
    {
        TypeName.CLINICAL_TEXT,
        TypeName.VITALS,
        TypeName.LAB_SERIES,
        TypeName.CXR_IMAGE,
        TypeName.CT_VOLUME,
        TypeName.MRI_VOLUME,
        TypeName.ALLERGY_HISTORY,
        TypeName.MEDICATION_LIST,
        TypeName.HOME_MEDICATION_REVIEW,
        TypeName.CONFIRMED_RESULT,
        TypeName.ENCOUNTER_DIAGNOSIS,
    }
)
OUTPUT_TYPES: frozenset[TypeName] = frozenset(set(TypeName) - DATA_ITEM_TYPES)


class DataPolicy(StrEnum):
    """Where data may be sent. Enforced by the Model Gateway (Sem1 R72).

    MIMIC data (PhysioNet DUA) and partner-hospital data never leave team machines,
    not even to enterprise / zero-retention endpoints.
    """

    LOCAL_ONLY = "local_only"
    EXTERNAL_ALLOWED = "external_allowed"


def most_restrictive(policies: list[DataPolicy] | set[DataPolicy]) -> DataPolicy:
    """Anything derived from local-only data is itself local-only."""
    return DataPolicy.LOCAL_ONLY if DataPolicy.LOCAL_ONLY in set(policies) else DataPolicy.EXTERNAL_ALLOWED


class SourceKind(StrEnum):
    MIMIC_IV = "mimic_iv"
    MIMIC_IV_ED = "mimic_iv_ed"
    MIMIC_IV_NOTE = "mimic_iv_note"
    MIMIC_CXR = "mimic_cxr"
    CT_RATE = "ct_rate"
    BRATS = "brats"
    HOSPITAL = "hospital"
    SYNTHETIC = "synthetic"
    VOICE_AGENT = "voice_agent"
    STAFF_ENTRY = "staff_entry"
    HUMAN_CHECKPOINT = "human_checkpoint"


RESTRICTED_SOURCES: frozenset[SourceKind] = frozenset(
    {
        SourceKind.MIMIC_IV,
        SourceKind.MIMIC_IV_ED,
        SourceKind.MIMIC_IV_NOTE,
        SourceKind.MIMIC_CXR,
        SourceKind.HOSPITAL,
    }
)
"""Always local_only; an explicit external_allowed is rejected."""

OPEN_SOURCES: frozenset[SourceKind] = frozenset({SourceKind.SYNTHETIC, SourceKind.VOICE_AGENT})
"""Default to external_allowed: team-made synthetic data and scripted role-play."""

LOCAL_BY_DEFAULT_SOURCES: frozenset[SourceKind] = frozenset({SourceKind.CT_RATE, SourceKind.BRATS})
"""Public datasets whose licence for external APIs hasn't been checked yet: local_only unless set explicitly.

Every other source (staff entry, human checkpoint) must state its data_policy explicitly,
because what it contains depends on the case.
"""


class Source(Contract):
    """Where a data item came from (dataset + table, Voice Agent, staff entry, ...)."""

    kind: SourceKind
    dataset_version: str | None = Field(default=None, examples=["2.2"])
    table: str | None = Field(default=None, examples=["ed/triage", "hosp/prescriptions"])
    record_id: str | None = Field(default=None, description="Row / study id in the original source.")

    @property
    def restricted(self) -> bool:
        return self.kind in RESTRICTED_SOURCES

    @property
    def open_by_default(self) -> bool:
        return self.kind in OPEN_SOURCES


def require_discriminator(field: str):
    """json_schema_extra hook: list the union tag as required in the published JSON Schema.

    Python callers may omit it (it has a default), but on the wire it is what selects
    the union member, so clients must always send it.
    """

    def hook(schema: dict[str, Any]) -> None:
        required = schema.setdefault("required", [])
        if field not in required:
            required.insert(0, field)

    return hook


class StaffRole(StrEnum):
    NURSE = "nurse"
    DOCTOR = "doctor"
    PHARMACIST = "pharmacist"
    ADMIN = "admin"


class CodeSystem(StrEnum):
    RXNORM = "rxnorm"
    TMT = "tmt"
    NDC = "ndc"
    GSN = "gsn"
    LOINC = "loinc"
    MIMIC_ITEMID = "mimic_itemid"
    LOCAL = "local"


class MedicationEntry(Contract):
    """One drug line from any source (home list, conversation, new order)."""

    name: str = Field(description="Name as written in the source (brand, generic, Thai or English).")
    generic_name: str | None = None
    code: str | None = Field(default=None, description="Selected product or source-system code.")
    code_system: CodeSystem | None = None
    dose_value: float | None = Field(default=None, ge=0)
    dose_unit: str | None = None
    route: str | None = None
    frequency: str | None = Field(default=None, examples=["BID", "q8h", "วันละ 2 ครั้ง"])
    raw_text: str | None = None
    tmt_release: str | None = Field(default=None, pattern=r"^TMTRF[0-9]{8}$", exclude_if=lambda value: value is None)
    label_strength: str | None = Field(
        default=None, max_length=120, exclude_if=lambda value: value is None,
        description="Strength printed on the product label, separate from the patient's dose.",
    )
    dosage_form: str | None = Field(default=None, max_length=120, exclude_if=lambda value: value is None)


class ImageFormat(StrEnum):
    DICOM = "dicom"
    NIFTI = "nifti"
    PNG = "png"
    JPEG = "jpeg"


class FileRef(Contract):
    """Pointer to a file in object storage. Bytes never travel inside the contract.

    sha256 is required: it is the file's identity for caching and replay (if the bytes
    behind a URI change, the hash changes). The upload endpoint always returns it.
    """

    uri: str = Field(examples=["s3://medx-dev/patients/p001/cxr/s123.dcm"])
    content_type: str | None = None
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int | None = Field(default=None, ge=0)


def canonical(value: Any) -> Any:
    """Convert to a JSON-able form whose hash does not depend on representation.

    Datetimes become UTC ISO strings (same instant -> same string whatever the offset),
    enums become their values, Pydantic models are dumped, sets are sorted.
    """
    if isinstance(value, BaseModel):
        return canonical(value.model_dump(mode="python"))
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError("cannot hash a naive datetime")
        return value.astimezone(UTC).isoformat()
    if isinstance(value, Enum):
        return canonical(value.value)
    if isinstance(value, dict):
        return {str(canonical(k)): canonical(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [canonical(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted((canonical(v) for v in value), key=lambda v: json.dumps(v, sort_keys=True))
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("cannot hash a non-finite float")
    return value


def stable_hash(payload: Any) -> str:
    """sha256 of canonical JSON. Used for Snapshot hashes and Cache Keys."""
    blob = json.dumps(canonical(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()
