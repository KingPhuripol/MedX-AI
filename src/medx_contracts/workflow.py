"""Managed encounter workflow contract."""

from enum import StrEnum
from typing import Annotated, Literal

from pydantic import ConfigDict, Field

from .api import DecisionRequest, VoiceMode
from .common import Contract, StaffRole, Timestamp
from .outputs import Alerts

CommandId = Annotated[str, Field(min_length=1, max_length=128)]
EncounterId = Annotated[str, Field(min_length=1, max_length=64)]
WorkItemId = Annotated[str, Field(min_length=1, max_length=64)]


class EncounterCreate(Contract):
    command_id: CommandId
    expected_current_encounter_id: EncounterId | None = None


class EncounterView(Contract):
    model_config = ConfigDict(from_attributes=True)

    encounter_id: str
    patient_id: str
    opened_by: str
    opened_at: Timestamp
    retired_at: Timestamp | None = None
    revision: int = Field(ge=1)


class WorkKind(StrEnum):
    INTAKE = "intake"
    T1_REVIEW = "t1_review"
    DOCTOR_CONSULT = "doctor_consult"
    T2_REVIEW = "t2_review"
    PHARMACY_REVIEW = "pharmacy_review"
    ORDER_REVISION = "order_revision"


class WorkStatus(StrEnum):
    OPEN = "open"
    BLOCKED = "blocked"
    COMPLETED = "completed"
    SUPERSEDED = "superseded"


class ReferralDepartment(StrEnum):
    CARDIOLOGY = "cardiology"
    INTERNAL_MEDICINE = "internal_medicine"
    EMERGENCY = "emergency"
    NEUROLOGY = "neurology"
    SURGERY = "surgery"
    ENT = "ent"


class WorkItemView(Contract):
    model_config = ConfigDict(from_attributes=True)

    work_item_id: str
    encounter_id: str
    kind: WorkKind
    owner_role: StaffRole
    assignee_id: str | None = None
    status: WorkStatus
    blocked_reason: str | None = None
    revision: int = Field(ge=1)
    compile_job_id: int | None = None
    graph_id: str | None = None
    checkpoint_node_id: str | None = None
    order_item_id: str | None = None
    trigger_seq: int | None = None
    created_at: Timestamp
    updated_at: Timestamp


class EncounterActionView(Contract):
    model_config = ConfigDict(from_attributes=True)

    action_id: str
    encounter_id: str
    kind: str
    actor_id: str
    command_id: CommandId | None = None
    created_at: Timestamp
    work_item_id: str | None = None
    graph_id: str | None = None
    checkpoint_node_id: str | None = None
    order_item_id: str | None = None
    replacement_item_id: str | None = None
    related_action_id: str | None = None
    confirmation_item_id: str | None = None
    reason: str | None = None
    reviewed_order_ids: list[str] = Field(default_factory=list)
    snapshot_hash: str | None = None
    department: str | None = None
    handoff_source: Literal["manual", "checkpoint"] | None = None
    handoff_basis_graph_id: str | None = Field(
        default=None, description="T1 attempt at a manual handoff, including a graph ID reserved for compilation."
    )


class WorkflowReviewView(Contract):
    stage: Literal["t1", "t2", "t3"]
    job_id: int
    graph_id: str
    checkpoint_node_id: str | None = None
    failure_code: str | None = None
    stale_reason: str | None = None
    last_usable_graph_id: str | None = None
    last_usable_checkpoint_node_id: str | None = None


class WorkflowCommandOption(Contract):
    kind: str
    work_item_id: WorkItemId
    expected_revision: int = Field(ge=1)
    order_item_ids: list[str] = Field(default_factory=list)


class EncounterWorkflow(Contract):
    encounter: EncounterView
    work_items: list[WorkItemView]
    actions: list[EncounterActionView]
    alerts: list[Alerts] = Field(default_factory=list)
    alert_graph_ids: dict[str, list[str]] = Field(
        default_factory=dict, description="For each alert output ID, live graphs that used the output, including cache hits."
    )
    active_order_ids: list[str] = Field(default_factory=list)
    reviews: list[WorkflowReviewView] = Field(default_factory=list)
    available_commands: list[WorkflowCommandOption] = Field(default_factory=list)
    current_handoff_action_id: str | None = None


class _WorkCommand(Contract):
    command_id: CommandId
    work_item_id: WorkItemId
    expected_revision: int = Field(strict=True, ge=1)


class CompleteNoMedication(_WorkCommand):
    kind: Literal["complete_no_medication"]
    note: str | None = Field(default=None, max_length=4000)


class ReferToDepartment(_WorkCommand):
    kind: Literal["refer_to_department"]
    department: ReferralDepartment
    rationale: str | None = Field(default=None, max_length=4000)


class HoldPrescription(_WorkCommand):
    kind: Literal["hold_prescription"]
    order_item_id: str = Field(min_length=1, max_length=128)
    reason: str = Field(min_length=1, max_length=4000)


class RecordPharmacyReview(_WorkCommand):
    kind: Literal["record_pharmacy_review"]
    decision: DecisionRequest


class RetryStage(_WorkCommand):
    kind: Literal["retry_stage"]


WorkflowCommand = Annotated[
    CompleteNoMedication | ReferToDepartment | HoldPrescription | RecordPharmacyReview | RetryStage,
    Field(discriminator="kind"),
]


class EncounterVoiceRequest(Contract):
    mode: Literal[VoiceMode.CASCADE] = VoiceMode.CASCADE
    language: Literal["th"] = "th"
