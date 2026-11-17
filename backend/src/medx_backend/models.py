"""Database tables (S1-R58).

Each contract record (data item, graph, output, confirmation) is stored as its full JSON in a
`payload` JSONB column, plus a few indexed columns for the queries the API needs. The contract
stays the single source of truth: payloads are validated with the contract types on the way in
and on the way out.

Append-only (DESIGN.md C12): data items, outputs, checkpoint decisions, the audit log, live
events and the voice usage log can't be updated or deleted, and a graph can't be deleted or
changed except for its `status`. The migrations add triggers that enforce this in Postgres. Node
runs and voice sessions do change: they are run state, not records.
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
    created_at: Mapped[datetime] = mapped_column(TZ)
    created_by: Mapped[str | None] = mapped_column(ForeignKey("users.user_id"))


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

    __table_args__ = (
        Index("ix_data_items_patient_available", "patient_id", "available_at"),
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

    # A patient's graphs in order (GET /patients/{id}/graphs, the newest graph in the queue).
    __table_args__ = (Index("ix_graphs_patient_created", "patient_id", "created_at"),)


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

    __table_args__ = (
        Index("uq_voice_sessions_one_active", "patient_id", unique=True, postgresql_where=text("status = 'active'")),
        CheckConstraint(
            "status IN ('active', 'extracting', 'completed', 'failed', 'expired')", name="known_status"
        ),
        CheckConstraint("status <> 'completed' OR result_item_id IS NOT NULL", name="completed_has_result"),
        CheckConstraint("status <> 'failed' OR error IS NOT NULL", name="failed_has_error"),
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


APPEND_ONLY_TABLES = ("data_items", "outputs", "checkpoint_decisions", "audit_log", "events", "voice_usage")
