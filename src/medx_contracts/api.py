"""R53 draft: Backend API contract shared by the Clinical Dashboard, the Voice Agent and the Backend.

This module defines request/response models and a FastAPI *stub* whose only job is to
produce the OpenAPI spec (`scripts/export_schemas.py`). Every handler returns 501.
The real implementation belongs to the Backend (Sem1 R58-R64).
"""

# No `from __future__ import annotations` here: FastAPI resolves route annotations at
# runtime, and the routes below import their FastAPI types locally.
from enum import StrEnum

from pydantic import ConfigDict, Field, model_validator

from .common import CONTRACT_VERSION, Contract, FileRef, StaffRole, Timestamp
from .data import ConfirmedResult, Decision, NewDataItem, PatientDataItem
from .graph import CaseGraph, GraphReason, GraphStatus, NodeRun, ProviderRef
from .medication_screening import (
    MAX_SCREEN_ROWS,
    FestScreeningReport,
    FestScreeningRow,
    MedicationScreeningRequest,
    TMTProductMatches,
)
from .outputs import Alert, MedicationIssue, NodeOutput
from .snapshot import Snapshot

# ---------------------------------------------------------------- auth / users


class LoginRequest(Contract):
    model_config = ConfigDict(str_strip_whitespace=False)  # never alter a password

    username: str
    password: str


class User(Contract):
    user_id: str
    display_name: str
    role: StaffRole


class TokenResponse(Contract):
    access_token: str
    token_type: str = "bearer"
    expires_at: Timestamp
    user: User


# ---------------------------------------------------------------- patients


class Sex(StrEnum):
    FEMALE = "female"
    MALE = "male"
    OTHER = "other"
    UNKNOWN = "unknown"


class PatientCreate(Contract):
    display_name: str = Field(min_length=1, max_length=200, description="Synthetic / de-identified name only.")
    sex: Sex = Sex.UNKNOWN
    age_years: int | None = Field(default=None, ge=18, le=120, description="Evaluation scope is 18+.")
    encounter_id: str | None = None


class Patient(PatientCreate):
    patient_id: str
    synthetic: bool = True
    created_at: Timestamp


class Stage(StrEnum):
    """Front Door stage (proposal 3.5)."""

    T1_NURSE = "t1_nurse"
    T2_DOCTOR = "t2_doctor"
    T3_PHARMACIST = "t3_pharmacist"
    DONE = "done"


class QueueEntry(Contract):
    patient: Patient
    stage: Stage
    waiting_for: StaffRole | None = None
    latest_graph_id: str | None = None
    pending_checkpoints: int = 0
    critical_alerts: int = 0
    updated_at: Timestamp


class ItemCreated(Contract):
    item_id: str
    graph_id: str | None = Field(default=None, description="New graph version compiled because of this item, if any.")


# ---------------------------------------------------------------- graphs


class GraphSummary(Contract):
    graph_id: str
    version: int
    reason: GraphReason
    status: GraphStatus
    assessment_time: Timestamp
    created_at: Timestamp
    encounter_id: str | None = None
    experiment: bool = False


class GraphDetail(Contract):
    graph: CaseGraph
    status: GraphStatus
    node_runs: list[NodeRun]
    outputs: list[NodeOutput]


class RegenerateRequest(Contract):
    """Build a new graph version from an existing one.

    Targets are node_ids of the parent graph, so one of two CXR readers can be swapped alone.
    The Backend rejects ids that don't exist and removals that aren't Reader nodes
    (mandatory nodes can never be removed), then runs check_graph on the result.
    """

    provider_overrides: dict[str, ProviderRef] = Field(default_factory=dict, description="node_id -> new Provider")
    remove_node_ids: list[str] = Field(default_factory=list, description="Ablation: Reader node_ids to drop.")

    @model_validator(mode="after")
    def _consistent(self) -> "RegenerateRequest":
        if not self.provider_overrides and not self.remove_node_ids:
            raise ValueError("nothing to regenerate: give provider_overrides and/or remove_node_ids")
        both = set(self.provider_overrides) & set(self.remove_node_ids)
        if both:
            raise ValueError(f"nodes both overridden and removed: {sorted(both)}")
        return self


# ---------------------------------------------------------------- human checkpoints


class CheckpointStatus(StrEnum):
    WAITING = "waiting"
    DECIDED = "decided"


class Checkpoint(Contract):
    checkpoint_id: str = Field(description="'{graph_id}:{node_id}'")
    graph_id: str
    node_id: str
    patient_id: str
    reviewer_role: StaffRole
    status: CheckpointStatus
    outputs: list[NodeOutput] = Field(description="Results to review (Reasoning / Pharma Agent outputs).")
    alerts: list[Alert] = Field(default_factory=list, description="Red-flag alerts, shown regardless of the model.")
    created_at: Timestamp


class ReviewRequest(Contract):
    output_id: str
    decision: Decision
    edited_output: NodeOutput | None = Field(
        default=None,
        description="Only for 'edit': the edited copy with a NEW output_id and the same output_type.",
    )

    @model_validator(mode="after")
    def _payload(self) -> "ReviewRequest":
        if self.decision is Decision.EDIT:
            if self.edited_output is None:
                raise ValueError("edit needs edited_output")
            if self.edited_output.output_id == self.output_id:
                raise ValueError("edited_output needs a new output_id")
        elif self.edited_output is not None:
            raise ValueError(f"{self.decision} must not include edited_output")
        return self


class DecisionRequest(Contract):
    """One submission per checkpoint, with a review for every output shown.

    The Backend rejects it (422) if any shown output has no review, and (409) if the
    checkpoint was already decided: the first decision wins. Actor, role, time and
    data_policy come from the server, not the client.
    """

    reviews: list[ReviewRequest] = Field(min_length=1)
    comment: str | None = None

    @model_validator(mode="after")
    def _unique(self) -> "DecisionRequest":
        ids = [r.output_id for r in self.reviews]
        if len(ids) != len(set(ids)):
            raise ValueError("each output can only be reviewed once")
        return self


# ---------------------------------------------------------------- voice


class VoiceMode(StrEnum):
    CASCADE = "cascade"
    REALTIME = "realtime"


class VoiceSessionRequest(Contract):
    patient_id: str
    mode: VoiceMode = VoiceMode.CASCADE
    language: str = "th"


class VoiceSessionStatus(StrEnum):
    ACTIVE = "active"
    """Conversation in progress."""
    EXTRACTING = "extracting"
    """Conversation ended; transcript -> ClinicalText extraction is running."""
    COMPLETED = "completed"
    """ClinicalText saved; result_item_id points to it."""
    FAILED = "failed"
    EXPIRED = "expired"
    """Token expired before the conversation finished. Start a new session."""


class VoiceSession(Contract):
    """One intake conversation. At most one active session per patient.

    After a browser reload the dashboard calls GET /voice/sessions?patient_id=... to find
    the session again. Status changes are also pushed as `voice_session_updated` events.
    """

    session_id: str
    patient_id: str
    mode: VoiceMode
    status: VoiceSessionStatus
    server_url: str = Field(description="e.g. LiveKit room URL")
    token: str | None = Field(
        default=None,
        description="Short-lived join token; only returned while active. The browser never holds provider API keys.",
    )
    joinable: bool = Field(default=False, description="The active session is ready for a room join.")
    expires_at: Timestamp
    result_item_id: str | None = Field(default=None, description="The saved ClinicalText, once completed.")
    error: str | None = None

    @model_validator(mode="after")
    def _status_fields(self) -> "VoiceSession":
        if self.status is VoiceSessionStatus.COMPLETED and self.result_item_id is None:
            raise ValueError("a completed session must point to its ClinicalText (result_item_id)")
        if self.status is not VoiceSessionStatus.ACTIVE and self.token is not None:
            raise ValueError("tokens are only returned for active sessions")
        if self.status is VoiceSessionStatus.FAILED and not self.error:
            raise ValueError("a failed session needs an error message")
        return self


# ---------------------------------------------------------------- live updates (SSE)


class EventType(StrEnum):
    ITEM_ADDED = "item_added"
    GRAPH_COMPILED = "graph_compiled"
    NODE_UPDATED = "node_updated"
    CHECKPOINT_WAITING = "checkpoint_waiting"
    CHECKPOINT_DECIDED = "checkpoint_decided"
    VOICE_SESSION_UPDATED = "voice_session_updated"
    WORKFLOW_UPDATED = "workflow_updated"


class Event(Contract):
    type: EventType
    patient_id: str
    graph_id: str | None = None
    node_id: str | None = None
    item_id: str | None = None
    session_id: str | None = None
    at: Timestamp


class Problem(Contract):
    detail: str
    code: str | None = None


# ---------------------------------------------------------------- FastAPI stub


def build_app():
    """Stub app used only to generate the OpenAPI document. Requires the `api` extra."""
    from fastapi import FastAPI, File, Header, HTTPException, Path, Query, Response, UploadFile
    from fastapi.openapi.utils import get_openapi

    from .workflow import (
        EncounterActionView,
        EncounterCreate,
        EncounterView,
        EncounterVoiceRequest,
        EncounterWorkflow,
        WorkflowCommand,
        WorkItemView,
        WorkStatus,
    )

    app = FastAPI(
        title="MedX Backend API",
        version=CONTRACT_VERSION,
        description=(
            "Draft contract (Sem1 R53) between the Clinical Dashboard, Voice Agent and Backend. "
            "All times are ISO 8601 with timezone. Data items use the shared types from medx_contracts."
        ),
    )

    def todo():
        raise HTTPException(status_code=501, detail="contract stub")

    errors = {401: {"model": Problem}, 403: {"model": Problem}, 404: {"model": Problem}}

    @app.post(
        "/auth/login",
        response_model=TokenResponse,
        tags=["auth"],
        responses={
            401: {"model": Problem, "description": "Wrong username or password, or the account is inactive."},
            429: {
                "model": Problem,
                "description": "Too many failed logins for this username from this address; see `Retry-After`.",
            },
        },
    )
    def login(body: LoginRequest):
        todo()

    @app.get("/me", response_model=User, tags=["auth"], responses=errors)
    def me():
        todo()

    @app.get(
        "/staff", response_model=list[User], tags=["auth"], responses=errors,
        description="Every staff account, including inactive ones, so records can show who acted. Staff only.",
    )
    def list_staff():
        todo()

    @app.get("/medications/catalogue", response_model=TMTProductMatches, tags=["medications"],
             responses={**errors, 503: {"model": Problem}})
    def search_medications(
        q: str = Query(min_length=1, max_length=120),
        strength: str | None = Query(default=None, max_length=120),
        form: str | None = Query(default=None, max_length=120),
    ):
        todo()

    @app.post("/medications/screen", response_model=FestScreeningReport, tags=["medications"],
              responses={**errors, 503: {"model": Problem}})
    def screen_medications(body: MedicationScreeningRequest):
        todo()

    @app.post("/medications/allergy-check", response_model=DraftAllergyCheck, tags=["medications"],
              responses={**errors, 503: {"model": Problem}})
    def check_draft_allergies(body: DraftAllergyCheckRequest):
        todo()

    @app.get("/queue", response_model=list[QueueEntry], tags=["patients"], responses=errors)
    def queue(role: StaffRole | None = Query(default=None, description="Defaults to the caller's role.")):
        todo()

    @app.post("/patients", response_model=Patient, status_code=201, tags=["patients"], responses=errors)
    def create_patient(body: PatientCreate):
        todo()

    @app.get("/patients/{patient_id}", response_model=Patient, tags=["patients"], responses=errors)
    def get_patient(patient_id: str = Path()):
        todo()

    @app.post(
        "/patients/{patient_id}/encounters",
        response_model=EncounterView, status_code=201, tags=["encounters"],
        responses={**errors, 409: {"model": Problem}, 422: {"model": Problem}},
    )
    def create_encounter(patient_id: str, body: EncounterCreate):
        todo()

    @app.get(
        "/patients/{patient_id}/encounters",
        response_model=list[EncounterView], tags=["encounters"], responses=errors,
    )
    def list_encounters(patient_id: str):
        todo()

    @app.get(
        "/encounters/{encounter_id}/workflow",
        response_model=EncounterWorkflow, tags=["encounters"], responses=errors,
    )
    def get_workflow(encounter_id: str):
        todo()

    @app.post(
        "/encounters/{encounter_id}/actions",
        response_model=EncounterActionView, status_code=201, tags=["encounters"],
        responses={**errors, 409: {"model": Problem}, 422: {"model": Problem}},
    )
    def apply_workflow_action(encounter_id: str, body: WorkflowCommand):
        todo()

    @app.get("/work-items", response_model=list[WorkItemView], tags=["encounters"], responses=errors)
    def list_work_items(
        role: StaffRole | None = Query(default=None, description="Defaults to the caller's role."),
        encounter_id: str | None = Query(default=None),
        status: list[WorkStatus] | None = Query(
            default=None,
            description="Defaults to open and blocked work. Ask for completed or superseded work to list past work.",
        ),
        updated_since: Timestamp | None = Query(
            default=None, description="Only work last changed at or after this time (inclusive)."
        ),
        limit: int | None = Query(
            default=None, ge=1, le=500,
            description="At most this many items. With a limit, the newest changes come first.",
        ),
    ):
        todo()

    @app.get(
        "/patients/{patient_id}/timeline",
        response_model=list[PatientDataItem],
        tags=["patients"],
        responses=errors,
        summary="All data items, ordered by available_at",
    )
    def timeline(patient_id: str, until: Timestamp | None = Query(default=None)):
        todo()

    @app.post(
        "/patients/{patient_id}/items",
        response_model=ItemCreated,
        status_code=201,
        tags=["patients"],
        summary="Add a data item; may trigger a new graph version",
        description=(
            "ConfirmedResult cannot be posted here; it is only created by a checkpoint decision. "
            "For live entries the Backend sets available_at to its receipt time and records the caller as "
            "the author. The source kind is checked against the caller's role or scope; data_policy follows the "
            "type's rules (DESIGN.md C9). "
            "item_id is client-generated: re-posting the same item is idempotent, a different item with an "
            "existing id is 409."
        ),
        responses={**errors, 409: {"model": Problem}, 422: {"model": Problem}},
    )
    def add_item(
        patient_id: str, body: NewDataItem,
        expected_latest_item_id: str | None = Query(default=None, max_length=128),
        use_server_lab_report_time: bool = Query(default=False),
    ):
        todo()

    @app.post(
        "/patients/{patient_id}/files",
        response_model=FileRef,
        status_code=201,
        tags=["patients"],
        description=(
            "Allowed types: PNG and JPEG images, DICOM (`application/dicom`), NIfTI `.nii.gz` "
            "(`application/gzip`), audio (WAV, MPEG, Ogg, WebM) and `application/octet-stream`. "
            "Other types get 415. Uploading the same bytes again returns the same FileRef."
        ),
        responses={
            **errors,
            413: {"model": Problem, "description": "File is larger than the server's limit."},
            415: {"model": Problem, "description": "Content type is not allowed."},
        },
    )
    def upload_file(patient_id: str, file: UploadFile = File()):
        todo()

    @app.get(
        "/patients/{patient_id}/files/{sha256}",
        tags=["patients"],
        response_class=Response,
        summary="Download an uploaded file (added in 1.1.0)",
        description=(
            "Streams the bytes through the Backend; there are no presigned storage URLs. `sha256` is the "
            "FileRef's sha256. The response has the stored content type, `ETag: \"<sha256>\"`, "
            "`Content-Disposition: inline` and a private `Cache-Control`. Send `If-None-Match` to get 304. "
            "404 if the patient has no file with this hash."
        ),
        responses={
            200: {
                "description": "The file's bytes.",
                "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
            },
            304: {"description": "Not modified (If-None-Match matched the ETag)."},
            **errors,
            502: {"model": Problem, "description": "The file is recorded but storage didn't return it."},
        },
    )
    def download_file(patient_id: str, sha256: str = Path(pattern=r"^[0-9a-f]{64}$")):
        todo()

    @app.get("/patients/{patient_id}/graphs", response_model=list[GraphSummary], tags=["graphs"], responses=errors)
    def list_graphs(patient_id: str):
        todo()

    @app.get("/graphs/{graph_id}", response_model=GraphDetail, tags=["graphs"], responses=errors)
    def get_graph(graph_id: str):
        todo()

    @app.get(
        "/graphs/{graph_id}/snapshot",
        response_model=Snapshot,
        tags=["graphs"],
        responses=errors,
        summary="The exact Snapshot the graph was compiled from (for Replay and audit)",
    )
    def get_snapshot(graph_id: str):
        todo()

    @app.post(
        "/graphs/{graph_id}/regenerate",
        response_model=GraphSummary,
        status_code=201,
        tags=["graphs"],
        responses={**errors, 422: {"model": Problem, "description": (
            "`regenerate_invalid`: a Provider override that is not the slot's default or an approved "
            "alternative, a removed node that is not a Reader, or a parent the Compiler did not build; "
            "every reason is in `detail`.")}},
        summary="Build a new graph version with swapped Providers or removed Readers",
        description=(
            "Compiles a child graph from the parent's exact Snapshot and runs it. The child is an experiment: "
            "it stays out of the live queue, timeline, confirmation log and live Snapshots."
        ),
    )
    def regenerate(graph_id: str, body: RegenerateRequest):
        todo()

    @app.get("/checkpoints", response_model=list[Checkpoint], tags=["checkpoints"], responses=errors)
    def list_checkpoints(
        patient_id: str | None = Query(default=None),
        status: CheckpointStatus = Query(default=CheckpointStatus.WAITING),
    ):
        todo()

    @app.post(
        "/checkpoints/{checkpoint_id}/decision",
        response_model=ConfirmedResult,
        status_code=201,
        tags=["checkpoints"],
        responses={
            **errors,
            409: {
                "model": Problem,
                "description": (
                    "`already_decided`: someone decided first. `not_waiting`: the checkpoint isn't waiting yet. "
                    "`id_conflict`: an edited output reuses an existing id."
                ),
            },
        },
        summary="Confirm, edit or reject; returns the saved ConfirmedResult",
    )
    def decide(checkpoint_id: str, body: DecisionRequest):
        todo()

    @app.get(
        "/patients/{patient_id}/confirmations",
        response_model=list[ConfirmedResult],
        tags=["checkpoints"],
        responses=errors,
        summary="Confirmation log (ConfirmedResult items) with actor and time",
    )
    def confirmations(patient_id: str):
        todo()

    @app.post(
        "/voice/sessions",
        response_model=VoiceSession,
        status_code=201,
        tags=["voice"],
        responses={**errors, 409: {"model": Problem, "description": "Patient already has an active session."}},
    )
    def voice_session(body: VoiceSessionRequest):
        todo()

    @app.post(
        "/encounters/{encounter_id}/voice/sessions",
        response_model=VoiceSession, status_code=201, tags=["voice"],
        responses={**errors, 409: {"model": Problem}, 422: {"model": Problem}},
    )
    def encounter_voice_session(encounter_id: str, body: EncounterVoiceRequest):
        todo()

    @app.get(
        "/voice/sessions",
        response_model=list[VoiceSession],
        tags=["voice"],
        responses=errors,
        summary="Find a patient's sessions again (e.g. after a browser reload), newest first",
    )
    def list_voice_sessions(patient_id: str = Query(), include_token: bool = Query(default=True)):
        todo()

    @app.get("/voice/sessions/{session_id}", response_model=VoiceSession, tags=["voice"], responses=errors)
    def get_voice_session(session_id: str, include_token: bool = Query(default=True)):
        todo()

    @app.get(
        "/events",
        tags=["events"],
        response_class=Response,
        responses={
            200: {
                "description": (
                    "Server-sent events. Each message is `event: <Event.type>` followed by `data: <Event as JSON>` "
                    "and a blank line. Clients re-fetch the referenced resource on each event. "
                    "Since 1.1.0 each message also has `id: <event id>` (an increasing integer), and lines starting "
                    "with `:` are heartbeats to ignore."
                ),
                "content": {"text/event-stream": {"schema": {"$ref": "#/components/schemas/Event"}}},
            },
            **errors,
        },
        summary="Server-sent events for live dashboard updates",
        description=(
            "Needs the staff bearer token in the `Authorization` header, like every other endpoint. Browser "
            "`EventSource` can't send headers, so use a fetch-based SSE client. To resume after a disconnect, send "
            "the last `id` you received as `Last-Event-ID`; newer events are sent first, then live ones."
        ),
    )
    def events(
        patient_id: str | None = Query(default=None),
        workflow: bool = Query(default=False, description="Include workflow_updated notifications."),
        last_event_id: int | None = Header(default=None, alias="Last-Event-ID", ge=0),
    ):
        todo()

    def openapi():
        if app.openapi_schema is None:
            schema = get_openapi(
                title=app.title, version=app.version, description=app.description, routes=app.routes
            )
            event_schema = Event.model_json_schema(ref_template="#/components/schemas/{model}")
            components = schema.setdefault("components", {}).setdefault("schemas", {})
            components.update(event_schema.pop("$defs", {}))
            components["Event"] = event_schema
            app.openapi_schema = schema
        return app.openapi_schema

    app.openapi = openapi
    return app


class DraftAllergyCheckRequest(Contract):
    """A prescription draft and the recorded allergens, checked before the batch is saved (1.15.0)."""

    allergens: list[str] = Field(default_factory=list, max_length=50, description="Recorded allergen names.")
    rows: list[FestScreeningRow] = Field(min_length=1, max_length=MAX_SCREEN_ROWS)


class DraftAllergyCheck(Contract):
    """Possible allergy conflicts in a draft, by the TMT rules pharmacy screening runs after saving. Advice only."""

    tmt_release: str
    issues: list[MedicationIssue] = Field(default_factory=list)
