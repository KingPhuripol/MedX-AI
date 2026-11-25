"""The voice session lifecycle (DESIGN.md C7, S1-R33), shared by the API (`api/voice.py`) and the
runtime's voice loop (`runtime/voice.py`).

- `change` is the one way a session's status changes. It writes the usage row, the audit entry and
  the `voice_session_updated` event, and for a final status (completed, failed, expired) it queues a
  `delete_room` outbox row, so a live LiveKit call ends. All in the caller's transaction.
- `expire_if_due` and `fail_if_overdue` close a session whose time is up: an active one past
  `expires_at` becomes expired, an extracting one past `extracting_deadline` becomes failed with
  `extracting_timeout`. Requests call them on the rows they touch; `sweep_one` does it for the
  runtime's periodic sweep.
- `queue` adds an outbox row (`dispatch` at creation, `delete_room` at the end). One per session and
  kind; a second call is a no-op.
"""

from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from medx_contracts.api import VoiceSessionStatus
from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from . import events, models, store

Status = VoiceSessionStatus
FINAL = frozenset({Status.COMPLETED, Status.FAILED, Status.EXPIRED})
OPEN = (str(Status.ACTIVE), str(Status.EXTRACTING))

DISPATCH, DELETE_ROOM = "dispatch", "delete_room"
CLAIM_TIMEOUT = timedelta(seconds=90)
WORKER_UNAVAILABLE = "voice_worker_unavailable"
EXTRACTING_TIMEOUT = "extracting_timeout"
"""The `error` of a session the sweep failed because extraction never finished."""


def room_name(session_id: str) -> str:
    return f"medx-voice-{session_id}"


def speaker_identity(session_id: str) -> str:
    """The fixed LiveKit identity of the session creator's token: the only participant who may publish."""
    return f"speaker-{session_id}"


def observer_identity(user_id: str) -> str:
    """A subscribe-only identity for another staff reader. Random per read, so two tabs don't kick each other."""
    return f"observer-{user_id}-{uuid4().hex[:8]}"


def actor_name(actor: models.User | models.ServiceAccount | None) -> str | None:
    if actor is None:
        return None
    return actor.name if isinstance(actor, models.ServiceAccount) else actor.user_id


def usage(
    session: AsyncSession, row: models.VoiceSessionRow, event: str, at: datetime, actor: str | None,
    report: Any = None,
) -> None:
    """One usage row. `report` is an api.voice.UsageReport or None."""
    numbers = report.model_dump() if report is not None else {}
    session.add(
        models.VoiceUsage(at=at, session_id=row.session_id, patient_id=row.patient_id, event=event, actor=actor,
                          **numbers)
    )


async def get_dispatch(session: AsyncSession, session_id: str) -> models.VoiceOutbox | None:
    o = models.VoiceOutbox
    return await session.scalar(select(o).where(o.session_id == session_id, o.kind == DISPATCH))


async def queue(session: AsyncSession, row: models.VoiceSessionRow, kind: str, at: datetime) -> None:
    """Add the session's `kind` outbox row to the transaction, unless it already has one."""
    await session.execute(
        insert(models.VoiceOutbox)
        .values(kind=kind, session_id=row.session_id, room=room_name(row.session_id),
                request_id=f"vo-{uuid4().hex}", status="pending", attempts=0, created_at=at)
        .on_conflict_do_nothing(index_elements=["session_id", "kind"])
    )


async def change(
    session: AsyncSession, row: models.VoiceSessionRow, status: Status, at: datetime,
    actor: models.User | models.ServiceAccount | None, report: Any = None,
) -> None:
    """One real status change, with its usage row, audit entry, event and, at the end, room deletion.

    The caller holds the row's lock (`lock`) and commits."""
    row.status = str(status)
    if status in FINAL:
        row.ended_at = at
    usage(session, row, str(status), at, actor_name(actor), report)
    store.audit(
        session, actor_id=None if actor is None else store.actor_id(actor), action=f"voice_session_{status}",
        patient_id=row.patient_id, target_id=row.session_id, **({} if actor is None else store.actor_detail(actor)),
    )
    if status in FINAL:
        await queue(session, row, DELETE_ROOM, at)
    await events.voice_session_updated(session, patient_id=row.patient_id, session_id=row.session_id)


async def lock(session: AsyncSession, session_id: str) -> models.VoiceSessionRow | None:
    """The session row, locked until the transaction ends, so two requests can't change it at once."""
    q = select(models.VoiceSessionRow).where(models.VoiceSessionRow.session_id == session_id).with_for_update()
    return await session.scalar(q.execution_options(populate_existing=True))


def due(row: models.VoiceSessionRow, now: datetime) -> bool:
    """Whether the session's time is up: active past expires_at, or extracting past its deadline."""
    if row.status == Status.ACTIVE:
        return row.expires_at <= now
    if row.status == Status.EXTRACTING:
        return row.extracting_deadline is not None and row.extracting_deadline <= now
    return False


async def close_if_due(session: AsyncSession, row: models.VoiceSessionRow, now: datetime) -> bool:
    """Expire or time out the session if its time is up. True if this call changed it. The caller commits.

    Locks the row first (re-reading it), so a request that got there first wins."""
    if not due(row, now):
        return False
    row = await lock(session, row.session_id)
    if row is None or not due(row, now):
        return False
    if row.status == Status.ACTIVE:
        await change(session, row, Status.EXPIRED, now, actor=None)
    else:
        row.error = EXTRACTING_TIMEOUT
        await change(session, row, Status.FAILED, now, actor=None)
    return True


async def sweep_one(session: AsyncSession, now: datetime) -> str | None:
    """Close one session whose time is up, in the caller's transaction. Its id, or None when none is due.

    Sessions another transaction holds are skipped (SKIP LOCKED); the next sweep gets them."""
    s, o = models.VoiceSessionRow, models.VoiceOutbox
    # Older workers could leave a failed dispatch attached to an active session. Recover those
    # rows on startup as well as closing sessions whose deadline has passed.
    terminal_dispatch = select(o.id).where(
        o.session_id == s.session_id, o.kind == DISPATCH,
        or_(o.status == "failed", (o.status == "skipped") & (o.error == "livekit_not_allowlisted"),
            (o.status == "sent") & (s.worker_id.is_(None)) & (o.finished_at <= now - CLAIM_TIMEOUT)),
    ).exists()
    row = await session.scalar(
        select(s)
        .where(s.status.in_(OPEN),
               or_((s.status == str(Status.ACTIVE)) & ((s.expires_at <= now) | terminal_dispatch),
                   (s.status == str(Status.EXTRACTING)) & (s.extracting_deadline <= now)))
        .order_by(s.created_at, s.session_id)
        .limit(1)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    if row is None:
        return None
    if not await close_if_due(session, row, now):
        dispatch = await get_dispatch(session, row.session_id)
        if dispatch.status == "sent":
            row.error = WORKER_UNAVAILABLE
        else:
            row.error = "livekit_not_allowlisted" if dispatch.error == "livekit_not_allowlisted" else "livekit_dispatch_failed"
        await change(session, row, Status.FAILED, now, actor=None)
    return row.session_id
