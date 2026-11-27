"""Live events (S1-R63): one row in `events` per change the dashboard should see.

Write the event in the same transaction as the change, then commit. Inserting into `events`
sends `NOTIFY medx_events` (a trigger in the migration). Postgres delivers it only when the
transaction commits, so a change that rolls back never reaches a stream. The streams themselves
are in medx_backend.live.

Who writes which event:
- the backend: `item_added` (POST /patients/{id}/items, and the ConfirmedResult a checkpoint
  decision creates) and `checkpoint_decided`;
- the Case Graph Executor (S1-R65): `graph_compiled`, `node_updated` and `checkpoint_waiting`;
- voice sessions (S1-R33): `voice_session_updated`.
- managed encounters: `workflow_updated`.

Call these last, just before `commit()`. Each call flushes the session, then takes a lock that is
held until the transaction ends. That makes event ids become visible in id order: a stream that
has sent id 7 never later finds a newly committed id 6. NOTIFY already serializes commits the
same way, so the lock costs little.
"""

from typing import Any

from medx_contracts.api import Event, EventType
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from . import models, store

CHANNEL = "medx_events"
"""The Postgres NOTIFY channel. The payload is the new event's id."""

_ORDER_LOCK = 0x6D656478_6576
"""Key for pg_advisory_xact_lock that orders event inserts. Any constant works; this one spells "medxev"."""

LEGACY_TYPES = (
    EventType.ITEM_ADDED,
    EventType.GRAPH_COMPILED,
    EventType.NODE_UPDATED,
    EventType.CHECKPOINT_WAITING,
    EventType.CHECKPOINT_DECIDED,
    EventType.VOICE_SESSION_UPDATED,
)


async def record(
    session: AsyncSession,
    type: EventType,
    *,
    patient_id: str,
    graph_id: str | None = None,
    node_id: str | None = None,
    item_id: str | None = None,
    session_id: str | None = None,
) -> models.EventRow:
    """Add one event to the current transaction. The caller commits."""
    await session.flush()  # write the change itself first, so the lock below is held only briefly
    await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _ORDER_LOCK})
    row = models.EventRow(
        at=store.now(),
        type=str(EventType(type)),
        patient_id=patient_id,
        graph_id=graph_id,
        node_id=node_id,
        item_id=item_id,
        session_id=session_id,
    )
    session.add(row)
    await session.flush()
    return row


# ---------------------------------------------------------------- one helper per event type


async def item_added(session: AsyncSession, item: Any) -> models.EventRow:
    """A new patient data item, including a ConfirmedResult."""
    return await record(session, EventType.ITEM_ADDED, patient_id=item.patient_id, item_id=item.item_id)


async def graph_compiled(session: AsyncSession, *, patient_id: str, graph_id: str) -> models.EventRow:
    """The Compiler saved a new graph version."""
    return await record(session, EventType.GRAPH_COMPILED, patient_id=patient_id, graph_id=graph_id)


async def node_updated(session: AsyncSession, *, patient_id: str, graph_id: str, node_id: str) -> models.EventRow:
    """A node run changed status (running, done, abstained, failed...)."""
    return await record(session, EventType.NODE_UPDATED, patient_id=patient_id, graph_id=graph_id, node_id=node_id)


async def checkpoint_waiting(
    session: AsyncSession, *, patient_id: str, graph_id: str, node_id: str
) -> models.EventRow:
    """A Human Checkpoint is ready for its reviewer."""
    return await record(
        session, EventType.CHECKPOINT_WAITING, patient_id=patient_id, graph_id=graph_id, node_id=node_id
    )


async def checkpoint_decided(
    session: AsyncSession, *, patient_id: str, graph_id: str, node_id: str, item_id: str
) -> models.EventRow:
    """A reviewer decided a checkpoint. `item_id` is the ConfirmedResult."""
    return await record(
        session,
        EventType.CHECKPOINT_DECIDED,
        patient_id=patient_id,
        graph_id=graph_id,
        node_id=node_id,
        item_id=item_id,
    )


async def voice_session_updated(session: AsyncSession, *, patient_id: str, session_id: str) -> models.EventRow:
    """A voice session changed status (DESIGN.md C7)."""
    return await record(session, EventType.VOICE_SESSION_UPDATED, patient_id=patient_id, session_id=session_id)


async def workflow_updated(session: AsyncSession, *, patient_id: str) -> models.EventRow:
    """The staff client should refresh this patient's managed workflow."""
    return await record(session, EventType.WORKFLOW_UPDATED, patient_id=patient_id)


# ---------------------------------------------------------------- reading


def to_contract(row: models.EventRow) -> Event:
    return Event(
        type=EventType(row.type),
        patient_id=row.patient_id,
        graph_id=row.graph_id,
        node_id=row.node_id,
        item_id=row.item_id,
        session_id=row.session_id,
        at=row.at,
    )


async def newest_id(session: AsyncSession) -> int:
    """The id of the newest event, or 0 when there are none."""
    return await session.scalar(select(func.coalesce(func.max(models.EventRow.id), 0)))


async def after(
    session: AsyncSession, after_id: int, *, patient_id: str | None = None, workflow: bool = False, limit: int = 500
) -> list[models.EventRow]:
    """Events with id > after_id, oldest first."""
    allowed = (*LEGACY_TYPES, EventType.WORKFLOW_UPDATED) if workflow else LEGACY_TYPES
    q = select(models.EventRow).where(models.EventRow.id > after_id, models.EventRow.type.in_(allowed))
    if patient_id is not None:
        q = q.where(models.EventRow.patient_id == patient_id)
    return list((await session.scalars(q.order_by(models.EventRow.id).limit(limit))).all())
