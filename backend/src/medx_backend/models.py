"""Database tables (S1-R58).

Each contract record (data item, graph, output, confirmation) is stored as its full JSON in a
`payload` JSONB column, plus a few indexed columns for the queries the API needs. The contract
stays the single source of truth: payloads are validated with the contract types on the way in
and on the way out.

Append-only (DESIGN.md C12): data items, outputs, checkpoint decisions, the audit log, live
events, encounter actions and the voice usage log can't be updated or deleted, and a graph can't be deleted or
changed except for its `status`. The migrations add triggers that enforce this in Postgres. Node
runs, voice sessions and the voice outbox do change: they are run state, not records.
"""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base

TZ = DateTime(timezone=True)


class User(Base):
    """Staff accounts. Demo users are seeded (medx_backend.seed); there is no sign-up."""

    __tablename__ = "users"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    display_name: Mapped[str] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(32))
    password_hash: Mapped[str] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(TZ)


class ServiceAccount(Base):
    """A machine caller (Voice Agent, Case Graph Compiler/Executor). Created with `python -m medx_backend.admin`.

    The token is shown once when the account is created. Only its sha256 is stored.
    """

    __tablename__ = "service_accounts"

    service_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    kind: Mapped[str] = mapped_column(String(32))
    scopes: Mapped[list[str]] = mapped_column(JSONB, default=list)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, comment="sha256 hex of the token.")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(TZ)


class Patient(Base):
    __tablename__ = "patients"

    patient_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(200))
    sex: Mapped[str] = mapped_column(String(16))
    age_years: Mapped[int | None] = mapped_column(Integer)
    encounter_id: Mapped[str | None] = mapped_column(String(64))
    synthetic: Mapped[bool] = mapped_column(Boolean, default=True)
    external_speech_ok: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"),
        comment="Internal, not in the contract. Voice sessions may use external speech services only for a patient "
        "with this set (seed role-play patients, `admin allow-external-speech`). `synthetic` doesn't allow it.",
    )
    created_at: Mapped[datetime] = mapped_column(TZ)
    created_by: Mapped[str | None] = mapped_column(ForeignKey("users.user_id"))


class Encounter(Base):
    """Managed visit identity. Retirement frees the patient's current intake slot."""

    __tablename__ = "encounters"

    encounter_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    patient_id: Mapped[str] = mapped_column(ForeignKey("patients.patient_id"))
    opened_by: Mapped[str] = mapped_column(ForeignKey("users.user_id"))
    opened_at: Mapped[datetime] = mapped_column(TZ)
    retired_at: Mapped[datetime | None] = mapped_column(TZ)
    revision: Mapped[int] = mapped_column(Integer, default=1, server_default=text("1"))

    __table_args__ = (
        Index("ix_encounters_patient_opened", "patient_id", "opened_at"),
        Index(
            "uq_encounters_current_patient", "patient_id", unique=True,
            postgresql_where=text("retired_at IS NULL"),
        ),
        CheckConstraint("revision > 0", name="positive_revision"),
        CheckConstraint("retired_at IS NULL OR retired_at >= opened_at", name="retirement_after_opening"),
    )


class DataItem(Base):
    """Every PatientDataItem, including ConfirmedResult. `payload` is the contract JSON."""

    __tablename__ = "data_items"

    item_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    patient_id: Mapped[str] = mapped_column(ForeignKey("patients.patient_id"), index=True)
    encounter_id: Mapped[str | None] = mapped_column(String(64))
    data_type: Mapped[str] = mapped_column(String(32))
    source_kind: Mapped[str] = mapped_column(String(32))
    data_policy: Mapped[str] = mapped_column(String(32))
    event_time: Mapped[datetime | None] = mapped_column(TZ)
    available_at: Mapped[datetime] = mapped_column(TZ)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    request_hash: Mapped[str] = mapped_column(
        String(64), comment="Hash of the item as the client sent it; a re-post with the same id must match (C5)."
    )
    author_id: Mapped[str | None] = mapped_column(ForeignKey("users.user_id"))
    author_service_id: Mapped[str | None] = mapped_column(
        ForeignKey("service_accounts.service_id"), comment="Set instead of author_id when a service posted the item."
    )
    created_at: Mapped[datetime] = mapped_column(TZ)
    seq: Mapped[int] = mapped_column(
        BigInteger,
        comment="Per-patient order of saving, 1, 2, 3...: assigned under the patient's lock, so it is also commit order.",
    )

    __table_args__ = (
        Index("ix_data_items_patient_available", "patient_id", "available_at"),
        Index("uq_data_items_patient_seq", "patient_id", "seq", unique=True),
        Index("ix_data_items_patient_type", "patient_id", "data_type"),
        CheckConstraint("author_id IS NULL OR author_service_id IS NULL", name="one_author"),
    )


class StoredFile(Base):
    """A file uploaded to object storage. One row per (patient, sha256): re-uploads are no-ops."""

    __tablename__ = "files"

    uri: Mapped[str] = mapped_column(String(512), primary_key=True)
    patient_id: Mapped[str] = mapped_column(ForeignKey("patients.patient_id"), index=True)
    sha256: Mapped[str] = mapped_column(String(64))
    content_type: Mapped[str | None] = mapped_column(String(128))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    uploaded_by: Mapped[str | None] = mapped_column(ForeignKey("users.user_id"))
    created_at: Mapped[datetime] = mapped_column(TZ)

    __table_args__ = (UniqueConstraint("patient_id", "sha256"),)


class Graph(Base):
    """One CaseGraph version. `graph` and `snapshot` never change; `status` is run state.

    `version` counts within one Regenerate chain, not per patient: the T1, T2 and T3 graphs
    of one visit are each version 1 (see medx_contracts.examples).
    """

    __tablename__ = "graphs"

    graph_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    patient_id: Mapped[str] = mapped_column(ForeignKey("patients.patient_id"))
    encounter_id: Mapped[str | None] = mapped_column(String(64))
    version: Mapped[int] = mapped_column(Integer)
    parent_graph_id: Mapped[str | None] = mapped_column(ForeignKey("graphs.graph_id"))
    reason: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(32))
    assessment_time: Mapped[datetime] = mapped_column(TZ)
    snapshot_hash: Mapped[str] = mapped_column(String(64))
    graph: Mapped[dict[str, Any]] = mapped_column(JSONB)
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB, comment="The exact Snapshot compiled from, for Replay.")
    created_at: Mapped[datetime] = mapped_column(TZ)
    reviewer_role: Mapped[str | None] = mapped_column(
        String(32), comment="The reviewer of the graph's Human Checkpoint (nurse, doctor, pharmacist); the stage."
    )
    experiment: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"),
        comment="A Regenerate / Ablation graph: its checkpoint stays out of the live queue and its "
        "ConfirmedResults never enter a live Snapshot.",
    )

    __table_args__ = (
        # A patient's graphs in order (GET /patients/{id}/graphs, the newest graph in the queue).
        Index("ix_graphs_patient_created", "patient_id", "created_at"),
        # Graphs the runtime's recovery scan looks at.
        Index("ix_graphs_runnable", "status", postgresql_where=text("status IN ('compiled', 'running')")),
    )


class CompileJob(Base):
    """A durable request to compile one stage graph (the Compiler's work queue).

    Inserted in the same transaction as the data item that starts it, so a job is never lost: the
    compile trigger is only a wake-up hint, and the runtime's periodic scan finds every pending job.
    The Snapshot cutoff is fixed here (the trigger item's `seq` and `available_at`), so an item saved
    later can't leak into this graph. `graph_id` is chosen up front, so a repeated compile can't make
    a second graph. A patient's jobs are compiled in `trigger_seq` order.
    """

    __tablename__ = "compile_jobs"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    patient_id: Mapped[str] = mapped_column(ForeignKey("patients.patient_id"))
    encounter_id: Mapped[str | None] = mapped_column(String(64))
    trigger_item_id: Mapped[str] = mapped_column(ForeignKey("data_items.item_id"))
    stage: Mapped[str] = mapped_column(String(8), comment="medx_graph.Stage: t1, t2 or t3.")
    cutoff: Mapped[datetime] = mapped_column(TZ, comment="Snapshot assessment time: the trigger item's available_at.")
    trigger_seq: Mapped[int] = mapped_column(
        BigInteger, comment="The trigger item's seq: the Snapshot has only items with seq <= this, even backdated ones."
    )
    graph_id: Mapped[str] = mapped_column(String(128), unique=True, comment="The id the compiled graph gets.")
    status: Mapped[str] = mapped_column(String(16), comment="pending, done or failed.")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    not_before: Mapped[datetime | None] = mapped_column(
        TZ, comment="Set when a runner claims the job (a short lease) and after a transient error (backoff)."
    )
    error: Mapped[str | None] = mapped_column(Text, comment="Why the compile failed (CompileError problems).")
    created_at: Mapped[datetime] = mapped_column(TZ)
    finished_at: Mapped[datetime | None] = mapped_column(TZ)
    managed_encounter_id: Mapped[str | None] = mapped_column(ForeignKey("encounters.encounter_id"))
    run_number: Mapped[int] = mapped_column(Integer, default=1, server_default=text("1"))

    __table_args__ = (
        Index(
            "uq_compile_jobs_trigger_stage", "trigger_item_id", "stage", unique=True,
            postgresql_where=text("managed_encounter_id IS NULL"),
        ),
        Index(
            "uq_compile_jobs_managed_run", "trigger_item_id", "stage", "managed_encounter_id", "run_number",
            unique=True, postgresql_where=text("managed_encounter_id IS NOT NULL"),
        ),
        Index("ix_compile_jobs_managed_encounter", "managed_encounter_id", "stage", "trigger_seq", "run_number"),
        Index("ix_compile_jobs_pending", "patient_id", "trigger_seq", postgresql_where=text("status = 'pending'")),
        CheckConstraint("status IN ('pending', 'done', 'failed')", name="known_status"),
        CheckConstraint("status <> 'failed' OR error IS NOT NULL", name="failed_has_error"),
        CheckConstraint("run_number > 0", name="positive_run_number"),
        CheckConstraint(
            "managed_encounter_id IS NULL OR managed_encounter_id IS NOT DISTINCT FROM encounter_id",
            name="managed_encounter_matches",
        ),
    )


class WorkItem(Base):
    """Persisted staff work for one managed encounter."""

    __tablename__ = "work_items"

    work_item_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    encounter_id: Mapped[str] = mapped_column(ForeignKey("encounters.encounter_id"))
    kind: Mapped[str] = mapped_column(String(32))
    owner_role: Mapped[str] = mapped_column(String(32))
    assignee_id: Mapped[str | None] = mapped_column(ForeignKey("users.user_id"))
    status: Mapped[str] = mapped_column(String(16))
    blocked_reason: Mapped[str | None] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(Integer, default=1, server_default=text("1"))
    compile_job_id: Mapped[int | None] = mapped_column(ForeignKey("compile_jobs.id"))
    graph_id: Mapped[str | None] = mapped_column(ForeignKey("graphs.graph_id"))
    checkpoint_node_id: Mapped[str | None] = mapped_column(String(128))
    order_item_id: Mapped[str | None] = mapped_column(ForeignKey("data_items.item_id"))
    trigger_seq: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(TZ)
    updated_at: Mapped[datetime] = mapped_column(TZ)

    __table_args__ = (
        ForeignKeyConstraint(["graph_id", "checkpoint_node_id"], ["node_runs.graph_id", "node_runs.node_id"]),
        CheckConstraint(
            "kind IN ('intake','t1_review','doctor_consult','t2_review','pharmacy_review','order_revision',"
            "'dispense')",
            name="known_kind",
        ),
        CheckConstraint("owner_role IN ('nurse','doctor','pharmacist','admin')", name="known_role"),
        CheckConstraint("status IN ('open','blocked','completed','superseded')", name="known_status"),
        CheckConstraint(
            "status <> 'blocked' OR (blocked_reason IS NOT NULL AND btrim(blocked_reason) <> '')",
            name="blocked_has_reason",
        ),
        CheckConstraint("revision > 0", name="positive_revision"),
        CheckConstraint("checkpoint_node_id IS NULL OR graph_id IS NOT NULL", name="checkpoint_has_graph"),
        CheckConstraint("kind <> 'order_revision' OR order_item_id IS NOT NULL", name="revision_has_order"),
        Index("ix_work_items_encounter_updated", "encounter_id", "updated_at"),
        Index("ix_work_items_role_status", "owner_role", "status", "assignee_id", "updated_at"),
        Index(
            "uq_work_items_active_slot", "encounter_id", "kind", unique=True,
            postgresql_where=text("kind <> 'order_revision' AND status IN ('open','blocked')"),
        ),
        Index(
            "uq_work_items_active_order_revision", "order_item_id", unique=True,
            postgresql_where=text("kind = 'order_revision' AND status IN ('open','blocked')"),
        ),
    )


class EncounterAction(Base):
    """An append-only workflow fact, including the saved result of a command."""

    __tablename__ = "encounter_actions"

    action_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    encounter_id: Mapped[str] = mapped_column(ForeignKey("encounters.encounter_id"))
    kind: Mapped[str] = mapped_column(String(32))
    actor_id: Mapped[str] = mapped_column(ForeignKey("users.user_id"))
    command_id: Mapped[str | None] = mapped_column(String(128))
    request_hash: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(TZ)
    work_item_id: Mapped[str | None] = mapped_column(ForeignKey("work_items.work_item_id"))
    graph_id: Mapped[str | None] = mapped_column(ForeignKey("graphs.graph_id"))
    checkpoint_node_id: Mapped[str | None] = mapped_column(String(128))
    order_item_id: Mapped[str | None] = mapped_column(ForeignKey("data_items.item_id"))
    replacement_item_id: Mapped[str | None] = mapped_column(ForeignKey("data_items.item_id"))
    related_action_id: Mapped[str | None] = mapped_column(ForeignKey("encounter_actions.action_id"))
    confirmation_item_id: Mapped[str | None] = mapped_column(
        ForeignKey("checkpoint_decisions.confirmation_item_id"), unique=True,
    )
    reason: Mapped[str | None] = mapped_column(Text)
    receipt: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default=text("'{}'::jsonb"))

    __table_args__ = (
        ForeignKeyConstraint(["graph_id", "checkpoint_node_id"], ["node_runs.graph_id", "node_runs.node_id"]),
        Index(
            "uq_encounter_actions_open_command", "encounter_id", "actor_id", "command_id", unique=True,
            postgresql_where=text("kind = 'encounter_opened' AND command_id IS NOT NULL"),
        ),
        Index(
            "uq_encounter_actions_work_command", "encounter_id", "actor_id", "command_id", unique=True,
            postgresql_where=text("kind <> 'encounter_opened' AND command_id IS NOT NULL"),
        ),
        CheckConstraint("(command_id IS NULL) = (request_hash IS NULL)", name="command_has_digest"),
        CheckConstraint("checkpoint_node_id IS NULL OR graph_id IS NOT NULL", name="checkpoint_has_graph"),
        CheckConstraint("replacement_item_id IS NULL OR related_action_id IS NOT NULL", name="replacement_has_hold"),
        Index("ix_encounter_actions_encounter_created", "encounter_id", "created_at"),
        Index(
            "uq_encounter_actions_hold_replacement", "related_action_id", unique=True,
            postgresql_where=text("replacement_item_id IS NOT NULL"),
        ),
    )


class GraphLease(Base):
    """Which runtime worker runs a graph (medx_graph.ports.Claim). Every run-state write checks the
    token and expiry in its own transaction; an expired lease may be taken over (recovery)."""

    __tablename__ = "graph_leases"

    graph_id: Mapped[str] = mapped_column(ForeignKey("graphs.graph_id"), primary_key=True)
    owner: Mapped[str] = mapped_column(String(128))
    token: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(TZ)


class GraphRetry(Base):
    """Backoff for a graph whose run failed unexpectedly (an exception, not a node failure).

    The recovery scan skips the graph until `not_before` and takes the earliest eligible graphs
    first, so one broken graph can't hold back newer work. After `runner.MAX_GRAPH_ATTEMPTS` the
    graph is marked failed, with a `graph_run_failed` audit entry.
    """

    __tablename__ = "graph_retries"

    graph_id: Mapped[str] = mapped_column(ForeignKey("graphs.graph_id"), primary_key=True)
    attempts: Mapped[int] = mapped_column(Integer)
    not_before: Mapped[datetime] = mapped_column(TZ)
    error: Mapped[str | None] = mapped_column(Text, comment="The exception type of the last failure, no patient text.")


class GatewayCall(Base):
    """The Model Gateway call log (R70): one row per attempt, written by medx_backend.runtime.PostgresCallSink.

    The start is committed before any request leaves; the outcome is filled in once (a conditional
    update). No foreign key to node_runs: the start is written before the node's run is saved, and a
    call may outlive a crashed run. Holds ids, hashes and safe codes only, never prompt or reply text.
    """

    __tablename__ = "gateway_calls"

    call_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    started_at: Mapped[datetime] = mapped_column(TZ, index=True)
    graph_id: Mapped[str | None] = mapped_column(String(128), index=True)
    node_id: Mapped[str | None] = mapped_column(String(128))
    node_run_id: Mapped[str | None] = mapped_column(String(300))
    voice_session_id: Mapped[str | None] = mapped_column(String(64))
    provider_name: Mapped[str] = mapped_column(String(200))
    provider_kind: Mapped[str | None] = mapped_column(String(32))
    revision: Mapped[str | None] = mapped_column(String(200))
    egress: Mapped[bool] = mapped_column(Boolean)
    attempt: Mapped[dict[str, Any]] = mapped_column(JSONB, comment="medx_gateway.CallAttempt as JSON.")
    status: Mapped[str | None] = mapped_column(String(16), comment="Empty until finished: outcome unknown.")
    finished_at: Mapped[datetime | None] = mapped_column(TZ)
    outcome: Mapped[dict[str, Any] | None] = mapped_column(JSONB, comment="medx_gateway.CallOutcome as JSON.")


class NodeRunRow(Base):
    """Executor state per node. Updated as the node runs (stack.md section 2)."""

    __tablename__ = "node_runs"

    graph_id: Mapped[str] = mapped_column(ForeignKey("graphs.graph_id"), primary_key=True)
    node_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    status: Mapped[str] = mapped_column(String(32))
    cache_key: Mapped[str | None] = mapped_column(String(64), index=True)
    output_ids: Mapped[list[str]] = mapped_column(JSONB, default=list)
    gateway_call_ids: Mapped[list[str]] = mapped_column(JSONB, default=list)
    started_at: Mapped[datetime | None] = mapped_column(TZ)
    finished_at: Mapped[datetime | None] = mapped_column(TZ)
    error: Mapped[str | None] = mapped_column(Text)

    # Checkpoints waiting for a reviewer (the queue, GET /checkpoints) without scanning every run.
    __table_args__ = (
        Index("ix_node_runs_waiting", "graph_id", postgresql_where=text("status = 'waiting_confirmation'")),
    )


class Output(Base):
    """Output Store. Node outputs, plus staff-edited copies made at a checkpoint (origin='staff_edit')."""

    __tablename__ = "outputs"

    output_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    graph_id: Mapped[str] = mapped_column(ForeignKey("graphs.graph_id"), index=True)
    node_id: Mapped[str] = mapped_column(String(128))
    output_type: Mapped[str] = mapped_column(String(32))
    data_policy: Mapped[str] = mapped_column(String(32))
    produced_at: Mapped[datetime] = mapped_column(TZ)
    origin: Mapped[str] = mapped_column(String(16), default="node")
    cache_key: Mapped[str | None] = mapped_column(String(64), index=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(TZ)

    __table_args__ = (Index("ix_outputs_graph_node", "graph_id", "node_id"),)


class CheckpointDecision(Base):
    """One row per decided checkpoint. The primary key makes the first decision win (C5)."""

    __tablename__ = "checkpoint_decisions"

    graph_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    node_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    confirmation_item_id: Mapped[str] = mapped_column(ForeignKey("data_items.item_id"), unique=True)
    actor_id: Mapped[str] = mapped_column(ForeignKey("users.user_id"))
    decided_at: Mapped[datetime] = mapped_column(TZ)

    __table_args__ = (
        ForeignKeyConstraint(["graph_id", "node_id"], ["node_runs.graph_id", "node_runs.node_id"]),
    )


class AuditEntry(Base):
    """Who did what, when. Written in the same transaction as the change it records."""

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(TZ, index=True)
    actor_id: Mapped[str | None] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(64))
    patient_id: Mapped[str | None] = mapped_column(String(64))
    target_id: Mapped[str | None] = mapped_column(String(256))
    detail: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)

    # GET /internal/audit filters by patient or actor and pages newest first by id.
    __table_args__ = (
        Index("ix_audit_log_patient_id_id", "patient_id", "id"),
        Index("ix_audit_log_actor_id_id", "actor_id", "id"),
    )


class EventRow(Base):
    """A live update for the dashboard (S1-R63), written in the same transaction as the change.

    Every insert sends `NOTIFY medx_events` (a trigger added by the migration), so the `/events`
    streams wake up. `id` is the SSE event id; clients resume with `Last-Event-ID`.
    """

    __tablename__ = "events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(TZ)
    type: Mapped[str] = mapped_column(String(32), comment="medx_contracts.api.EventType")
    patient_id: Mapped[str] = mapped_column(ForeignKey("patients.patient_id"))
    graph_id: Mapped[str | None] = mapped_column(String(128))
    node_id: Mapped[str | None] = mapped_column(String(128))
    item_id: Mapped[str | None] = mapped_column(String(128))
    session_id: Mapped[str | None] = mapped_column(String(128))

    __table_args__ = (Index("ix_events_patient_id_id", "patient_id", "id"),)


class VoiceSessionRow(Base):
    """One voice intake session (DESIGN.md C7). `status` changes; tokens are never stored.

    The partial unique index allows at most one `active` session per patient.
    """

    __tablename__ = "voice_sessions"

    session_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    patient_id: Mapped[str] = mapped_column(ForeignKey("patients.patient_id"), index=True)
    mode: Mapped[str] = mapped_column(String(16))
    language: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16))
    created_by: Mapped[str] = mapped_column(ForeignKey("users.user_id"))
    created_at: Mapped[datetime] = mapped_column(TZ)
    expires_at: Mapped[datetime] = mapped_column(TZ)
    result_item_id: Mapped[str | None] = mapped_column(ForeignKey("data_items.item_id"))
    error: Mapped[str | None] = mapped_column(Text)
    ended_at: Mapped[datetime | None] = mapped_column(TZ, comment="When the session reached its final status.")
    data_policy: Mapped[str] = mapped_column(
        String(32), default="local_only", server_default=text("'local_only'"),
        comment="Stored policy: external_allowed only for a patient with external_speech_ok, with "
        "MEDX_VOICE_EXTERNAL_SPEECH in dev or staging. The saved ClinicalText can't be less strict.",
    )
    speaker_identity: Mapped[str] = mapped_column(
        String(128), comment="The LiveKit identity of the creator's token, the only one that may publish audio."
    )
    generation: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"),
        comment="0 until a worker claims the session; then the fence every worker write must carry.",
    )
    worker_id: Mapped[str | None] = mapped_column(String(128), comment="The worker holding the claim.")
    worker_service_id: Mapped[str | None] = mapped_column(
        ForeignKey("service_accounts.service_id"),
        comment="The service account that claimed the session; every later worker write must come from it.",
    )
    claimed_at: Mapped[datetime | None] = mapped_column(TZ)
    extracting_deadline: Mapped[datetime | None] = mapped_column(
        TZ, comment="Set on entering extracting; the sweep fails the session after it (extracting_timeout)."
    )
    encounter_id: Mapped[str | None] = mapped_column(
        String(64), comment="The patient's encounter when the session was created; finalize stamps it on the intake."
    )

    __table_args__ = (
        Index("uq_voice_sessions_one_active", "patient_id", unique=True, postgresql_where=text("status = 'active'")),
        # The runtime's sweep: active sessions past expires_at, extracting ones past their deadline.
        Index("ix_voice_sessions_open", "status", postgresql_where=text("status IN ('active', 'extracting')")),
        CheckConstraint(
            "status IN ('active', 'extracting', 'completed', 'failed', 'expired')", name="known_status"
        ),
        CheckConstraint("status <> 'completed' OR result_item_id IS NOT NULL", name="completed_has_result"),
        CheckConstraint("status <> 'failed' OR error IS NOT NULL", name="failed_has_error"),
        CheckConstraint("data_policy IN ('local_only', 'external_allowed')", name="known_policy"),
        CheckConstraint("status <> 'extracting' OR extracting_deadline IS NOT NULL", name="extracting_has_deadline"),
        CheckConstraint("(generation = 0) = (worker_id IS NULL)", name="claim_has_worker"),
        CheckConstraint("(generation = 0) = (worker_service_id IS NULL)", name="claim_has_service"),
    )


class VoiceOutbox(Base):
    """LiveKit server calls owed for voice sessions (DESIGN.md C7), sent by the runtime's voice loop.

    A `dispatch` row is written in the same transaction as the session it dispatches the agent for,
    and a `delete_room` row in the same transaction as the session's final status, so neither is
    lost. `request_id` is fixed when the row is written and reused on every retry. One row per
    (session, kind).
    """

    __tablename__ = "voice_outbox"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(16), comment="dispatch or delete_room.")
    session_id: Mapped[str] = mapped_column(ForeignKey("voice_sessions.session_id"))
    room: Mapped[str] = mapped_column(String(128))
    request_id: Mapped[str] = mapped_column(String(64), unique=True)
    status: Mapped[str] = mapped_column(String(16), comment="pending, sent, skipped or failed.")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    not_before: Mapped[datetime | None] = mapped_column(
        TZ, comment="Set when the loop claims the row (a short lease) and after a failure (backoff)."
    )
    error: Mapped[str | None] = mapped_column(Text, comment="Last failure: a status code or exception type only.")
    dispatch_id: Mapped[str | None] = mapped_column(String(128), comment="LiveKit's id for the dispatch.")
    created_at: Mapped[datetime] = mapped_column(TZ)
    finished_at: Mapped[datetime | None] = mapped_column(TZ)

    __table_args__ = (
        UniqueConstraint("session_id", "kind", name="uq_voice_outbox_session_kind"),
        Index("ix_voice_outbox_pending", "id", postgresql_where=text("status = 'pending'")),
        CheckConstraint("kind IN ('dispatch', 'delete_room')", name="known_kind"),
        CheckConstraint("status IN ('pending', 'sent', 'skipped', 'failed')", name="known_status"),
    )


class VoiceUsage(Base):
    """Usage log for voice sessions (S2-R46): one row per token mint and per status change.

    The worker may report its numbers (audio length, model tokens...) with a status change.
    Append-only, like the audit log.
    """

    __tablename__ = "voice_usage"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(TZ, index=True)
    session_id: Mapped[str] = mapped_column(ForeignKey("voice_sessions.session_id"), index=True)
    patient_id: Mapped[str] = mapped_column(String(64), index=True)
    event: Mapped[str] = mapped_column(String(16), comment="minted, extracting, completed, failed or expired")
    actor: Mapped[str | None] = mapped_column(
        String(64), comment="Staff user id or service name; empty when the server did it (expiry)."
    )
    audio_seconds: Mapped[float | None] = mapped_column(Float)
    asr_seconds: Mapped[float | None] = mapped_column(Float)
    llm_tokens_in: Mapped[int | None] = mapped_column(BigInteger)
    llm_tokens_out: Mapped[int | None] = mapped_column(BigInteger)
    tts_characters: Mapped[int | None] = mapped_column(BigInteger)
    asr_model: Mapped[str | None] = mapped_column(String(128))
    llm_model: Mapped[str | None] = mapped_column(String(128))
    tts_model: Mapped[str | None] = mapped_column(String(128))


APPEND_ONLY_TABLES = (
    "data_items", "outputs", "checkpoint_decisions", "audit_log", "events", "voice_usage", "encounter_actions",
)
