"""`VoiceLoop`: the voice session side of the runtime (DESIGN.md C7, S1-R33), a sibling of `Runtime`
in the app lifespan.

Each tick it:
1. sweeps: an active session past `expires_at` becomes expired, an extracting one past its
   `extracting_deadline` becomes failed (`extracting_timeout`), one transaction per session, each
   with its event and a `delete_room` outbox row (voice_lifecycle.change);
2. sends the ready outbox rows to LiveKit's server API (medx_backend.livekit_api):
   - `dispatch`: CreateRoom, then CreateDispatch for the session's room with agent
     `MEDX_VOICE_AGENT_NAME` and metadata `{"session_id": ...}` only. livekit-server runs with room
     auto-create off, so this CreateRoom is the only way the room comes to exist (CreateRoom of an
     existing room returns it, so it is safe to repeat), and a patient's token can't re-create a
     deleted room. A session that is no longer active (or has expired) is `skipped`, and so is a
     local_only session when the LiveKit URLs are not on MEDX_VOICE_LOCAL_ONLY_ALLOWLIST
     (`livekit_not_allowlisted`). A retry first asks ListDispatch whether the earlier try went
     through (LiveKit has no idempotency key) and only sends again if the room has no dispatch for
     this session. A room that doesn't exist (Twirp `not_found`, or a ListDispatch timeout that
     ListRooms confirms) has none, so the retry sends; any other failure backs off like a failed send;
   - `delete_room`: DeleteRoom (a missing room counts as done).
   Without LiveKit settings every row is marked `skipped`.

A row is claimed in its own short transaction (FOR UPDATE SKIP LOCKED; `attempts` + 1 and a claim
lease in `not_before`), sent with no transaction open, and its outcome written after. A failure
backs off (5 s, 10 s, 20 s ... capped at 5 minutes); after MAX_ATTEMPTS the row is `failed`. A
process that dies mid-send leaves the row claimed until the lease passes; the retry then reconciles.
Several processes may run the loop: rows and sessions are taken with SKIP LOCKED.

Times come from `clock` (the real time; tests move it), so the sweep, the backoff and the
"session still active" check agree.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from medx_contracts import DataPolicy
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .. import models, store, voice_lifecycle
from ..livekit_api import LiveKitError, LiveKitServer, dispatch_field
from .jobs import retry_backoff

log = logging.getLogger("medx_backend.runtime.voice")

PENDING, SENT, SKIPPED, FAILED = "pending", "sent", "skipped", "failed"
MAX_ATTEMPTS = 8
"""Sends of one outbox row (claims count, so a send that keeps killing its process also ends)."""
CLAIM_LEASE = timedelta(seconds=60)
"""How long a claimed row is hidden from other loops while its call is in flight."""
MAX_SWEEP = 500
"""Sessions closed per tick at most; the rest wait for the next tick."""


@dataclass
class TickResult:
    swept: list[str] = field(default_factory=list)
    """Sessions this tick expired or timed out."""
    outbox: dict[int, str] = field(default_factory=dict)
    """Outbox row id -> the status this tick left it in."""


class VoiceLoop:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        livekit: LiveKitServer | None,
        *,
        agent_name: str = "medx-intake",
        scan_s: float = 5.0,
        clock: Callable[[], datetime] = store.now,
        stop_timeout_s: float = 15.0,
        local_only_allowed: bool = False,
        extracting_s: float = 120.0,
    ) -> None:
        self.sessionmaker = sessionmaker
        self.livekit = livekit
        self.agent_name = agent_name
        self.local_only_allowed = local_only_allowed
        """Whether local_only sessions may be dispatched to this LiveKit (livekit_api.local_only_allowed)."""
        self.extracting_s = extracting_s
        """MEDX_VOICE_EXTRACTING_SECONDS: the room must outlive the patient by this much (see `_dispatch`)."""
        self.scan_s = scan_s
        self.clock = clock
        self.stop_timeout_s = stop_timeout_s
        self._wake = asyncio.Event()
        self._loop: asyncio.Task | None = None
        self._tick_lock = asyncio.Lock()

    # ------------------------------------------------------------ lifecycle

    def start(self) -> None:
        if self._loop is None:
            self._loop = asyncio.create_task(self._run(), name="medx-voice-loop")

    async def stop(self) -> None:
        loop, self._loop = self._loop, None
        if loop is not None:
            loop.cancel()
            _, pending = await asyncio.wait([loop], timeout=self.stop_timeout_s)
            if pending:
                log.warning("voice loop stop: still running after %.0f s; giving up on it", self.stop_timeout_s)
        if self.livekit is not None:
            await self.livekit.aclose()

    def wake(self) -> None:
        """A hint that there is new outbox work (a session was created or ended)."""
        self._wake.set()

    async def _run(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # the database may be down; the next scan tries again
                log.exception("voice loop tick failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self.scan_s)
            self._wake.clear()

    # ------------------------------------------------------------ one round

    async def tick(self) -> TickResult:
        async with self._tick_lock:
            self._wake.clear()
            result = TickResult()
            for _ in range(MAX_SWEEP):
                async with self.sessionmaker() as session, session.begin():
                    closed = await voice_lifecycle.sweep_one(session, self.clock())
                if closed is None:
                    break
                result.swept.append(closed)
            while (row := await self._claim()) is not None:
                result.outbox[row.id] = await self._send(row)
            return result

    async def _claim(self) -> models.VoiceOutbox | None:
        """Claim the oldest ready row: count the attempt and hide it for CLAIM_LEASE, committed at once.

        Without LiveKit, or after MAX_ATTEMPTS, the row is finished here (skipped or failed) and
        returned with that status."""
        o, now = models.VoiceOutbox, self.clock()
        async with self.sessionmaker() as session, session.begin():
            row = await session.scalar(
                select(o).where(o.status == PENDING, or_(o.not_before.is_(None), o.not_before <= now))
                .order_by(o.id).limit(1).with_for_update(skip_locked=True)
            )
            if row is None:
                return None
            if self.livekit is None:
                row.status, row.error, row.finished_at = SKIPPED, "livekit_not_configured", now
            elif row.attempts >= MAX_ATTEMPTS:
                row.status, row.finished_at = FAILED, now
                row.error = f"gave up after {row.attempts} attempts ({row.error or 'never finished'})"
                log.warning("voice outbox row %s (%s) failed after %d attempts", row.id, row.kind, row.attempts)
            else:
                row.attempts += 1
                row.not_before = now + CLAIM_LEASE
            await session.flush()
            session.expunge(row)  # keeps the values just written, for use after the commit
            return row

    async def _send(self, row: models.VoiceOutbox) -> str:
        if row.status != PENDING:
            return row.status
        try:
            if row.kind == voice_lifecycle.DISPATCH:
                return await self._dispatch(row)
            await self.livekit.delete_room(room=row.room, request_id=row.request_id)
            return await self._finish(row, SENT)
        except LiveKitError as e:
            log.warning("voice outbox row %s (%s) attempt %d failed: %s", row.id, row.kind, row.attempts, e.code)
            return await self._retry_later(row, e.code)

    async def _dispatch(self, row: models.VoiceOutbox) -> str:
        async with self.sessionmaker() as session:
            s = await session.get(models.VoiceSessionRow, row.session_id)
            now = self.clock()
            active = s is not None and s.status == voice_lifecycle.Status.ACTIVE and s.expires_at > now
            local_only = s is not None and s.data_policy == str(DataPolicy.LOCAL_ONLY)
            seconds_left = (s.expires_at - now).total_seconds() if s is not None else 0.0
        if not active:
            return await self._finish(row, SKIPPED, error="session_not_active")
        if local_only and not self.local_only_allowed:
            log.warning("voice outbox row %s: local_only session and LiveKit is not allowlisted; not dispatched", row.id)
            return await self._finish(row, SKIPPED, error="livekit_not_allowlisted")
        if row.attempts > 1:
            # An earlier try may have reached LiveKit without an answer reaching us: look before sending again.
            for d in await self.livekit.list_dispatch(room=row.room):
                if dispatch_field(d, "agent_name", "agentName") == self.agent_name and _session_of(d) == row.session_id:
                    return await self._finish(row, SENT, dispatch_id=d.get("id"))
        # The room first: auto-create is off, so nothing else makes it. Nobody joined for longer than the session
        # has left: LiveKit closes it. Once the patient has left, LiveKit would close a room with only the agent in
        # it after `departure_timeout` (20 s by default), cutting off extraction; keep it until the session could
        # still be extracting. The backend deletes the room when the session ends anyway.
        await self.livekit.create_room(room=row.room, empty_timeout_s=int(seconds_left) + 1,
                                       departure_timeout_s=int(seconds_left + self.extracting_s) + 60,
                                       request_id=row.request_id)
        created = await self.livekit.create_dispatch(
            room=row.room, agent_name=self.agent_name, metadata=json.dumps({"session_id": row.session_id}),
            request_id=row.request_id,
        )
        return await self._finish(row, SENT, dispatch_id=created.get("id"))

    async def _finish(self, row: models.VoiceOutbox, status: str, *, error: str | None = None,
                      dispatch_id: str | None = None) -> str:
        o = models.VoiceOutbox
        values = {"status": status, "finished_at": self.clock(), "not_before": None}
        if error is not None:
            values["error"] = error
        if dispatch_id is not None:
            values["dispatch_id"] = str(dispatch_id)[:128]
        async with self.sessionmaker() as session, session.begin():
            await session.execute(update(o).where(o.id == row.id, o.status == PENDING).values(**values))
        return status

    async def _retry_later(self, row: models.VoiceOutbox, code: str) -> str:
        """The claim counted the attempt: back off, or fail the row after MAX_ATTEMPTS."""
        o = models.VoiceOutbox
        status = FAILED if row.attempts >= MAX_ATTEMPTS else PENDING
        values = {"error": code[:200], "status": status}
        if status == FAILED:
            values["finished_at"] = self.clock()
            log.warning("voice outbox row %s (%s) failed after %d attempts", row.id, row.kind, row.attempts)
        else:
            values["not_before"] = self.clock() + retry_backoff(row.attempts)
        async with self.sessionmaker() as session, session.begin():
            await session.execute(update(o).where(o.id == row.id, o.status == PENDING).values(**values))
        return status


def _session_of(dispatch: dict) -> str | None:
    try:
        meta = json.loads(dispatch.get("metadata") or "{}")
    except ValueError:
        return None
    return meta.get("session_id") if isinstance(meta, dict) else None


def build_voice_loop(settings, sessionmaker: async_sessionmaker[AsyncSession]) -> VoiceLoop:
    from ..livekit_api import local_only_allowed, make_livekit

    return VoiceLoop(
        sessionmaker, make_livekit(settings), agent_name=settings.voice_agent_name,
        scan_s=settings.runtime_scan_seconds, stop_timeout_s=settings.runtime_stop_timeout_seconds,
        local_only_allowed=local_only_allowed(settings), extracting_s=settings.voice_extracting_seconds,
    )
