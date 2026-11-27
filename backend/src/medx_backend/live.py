"""Pushing events to the dashboard as Server-Sent Events (S1-R63).

`EventHub` holds one Postgres connection per process that LISTENs on `medx_events`. Every open
`/events` stream shares it: a NOTIFY wakes all streams, and each one reads the new rows from the
`events` table. The table, not the notification, is the source of truth, so:
- a stream that resumes with `Last-Event-ID` replays the rows it missed;
- if the LISTEN connection drops, the hub reconnects, and streams still read the table at every
  heartbeat (every 15 s) in the meantime.
"""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime

import asyncpg
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from . import events, models

log = logging.getLogger("medx_backend.live")

HEARTBEAT_SECONDS = 15.0
RETRY_MS = 3000
"""How long a client should wait before reconnecting (the SSE `retry:` field)."""


def asyncpg_dsn(database_url: str) -> str:
    """The SQLAlchemy URL (postgresql+asyncpg://...) as a plain DSN for asyncpg."""
    return make_url(database_url).set(drivername="postgresql").render_as_string(hide_password=False)


class EventHub:
    """One LISTEN connection, shared by every stream in this process.

    `start()` never fails: if Postgres is down it keeps retrying in the background, and the
    streams fall back to reading the table at each heartbeat.
    """

    def __init__(self, database_url: str, *, timeout: float = 3.0, retry_seconds: float = 2.0, ping_seconds=30.0):
        self._dsn = asyncpg_dsn(database_url)
        self._timeout = timeout
        self._retry_seconds = retry_seconds
        self._ping_seconds = ping_seconds
        self._waiters: set[asyncio.Event] = set()
        self._task: asyncio.Task | None = None
        self.listening = asyncio.Event()
        """Set while the LISTEN connection is up (tests wait on it)."""

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="medx-events-listener")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    @contextlib.contextmanager
    def subscribe(self) -> Iterator[asyncio.Event]:
        """An asyncio.Event that is set whenever an event may have been committed."""
        wake = asyncio.Event()
        self._waiters.add(wake)
        try:
            yield wake
        finally:
            self._waiters.discard(wake)

    def wake_all(self) -> None:
        for wake in self._waiters:
            wake.set()

    def _on_notify(self, *_: object) -> None:
        self.wake_all()

    async def _run(self) -> None:
        while True:
            conn: asyncpg.Connection | None = None
            try:
                conn = await asyncpg.connect(self._dsn, timeout=self._timeout)
                lost = asyncio.Event()
                conn.add_termination_listener(lambda _, lost=lost: lost.set())
                await conn.add_listener(events.CHANNEL, self._on_notify)
                self.listening.set()
                self.wake_all()  # catch anything committed while we weren't listening
                while not lost.is_set():
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(lost.wait(), self._ping_seconds)
                    if not lost.is_set():
                        await conn.execute("SELECT 1", timeout=self._timeout)  # notice a silently dead socket
                log.warning("events listener connection closed; reconnecting")
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - any failure means "retry later"
                log.warning("events listener not connected (%s: %s); retrying", type(e).__name__, e)
            finally:
                self.listening.clear()
                if conn is not None and not conn.is_closed():
                    conn.terminate()  # synchronous, so it also works while being cancelled
            await asyncio.sleep(self._retry_seconds)


def sse_message(row) -> str:
    """One event in the SSE wire format: id, event type, then the contract Event as one line of JSON."""
    return f"id: {row.id}\nevent: {row.type}\ndata: {events.to_contract(row).model_dump_json()}\n\n"


async def stream(
    hub: EventHub,
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    patient_id: str | None = None,
    workflow: bool = False,
    last_event_id: int | None = None,
    heartbeat: float = HEARTBEAT_SECONDS,
    user_id: str | None = None,
    until: datetime | None = None,
) -> AsyncIterator[str]:
    """The text of one `/events` stream.

    Without `last_event_id` it starts with events committed after it opened. With one, it first
    replays newer events from the table. An id newer than any stored event (say, after a database
    reset) is treated as "now". A comment line (`: heartbeat`) is sent when nothing else was sent
    for `heartbeat` seconds, so proxies keep the connection open.

    The first message carries the starting `id`, so a client that reconnects before any event
    arrived still resumes from the right place.

    Login is checked for the whole stream, not only when it opens: the stream ends (with a
    `: login ended` comment) once `until` (the token's expiry) passes or `user_id` is deactivated.
    Both are checked before every read and at least at every heartbeat. The client then reconnects
    with a fresh token, or gets 401.

    The server stops the generator when the client goes away: Starlette cancels it on
    `http.disconnect`. Leaving the `with` block then unsubscribes from the hub.
    """
    with hub.subscribe() as wake:
        async with sessionmaker() as session:
            newest = await events.newest_id(session)
        cursor = newest if last_event_id is None else min(last_event_id, newest)
        yield f": connected\nretry: {RETRY_MS}\nid: {cursor}\n\n"
        while True:
            wake.clear()  # before reading, so a NOTIFY during the read isn't lost
            async with sessionmaker() as session:
                if not await _still_logged_in(session, user_id, until):
                    yield ": login ended\n\n"
                    return
                rows = await events.after(session, cursor, patient_id=patient_id, workflow=workflow)
                messages = [sse_message(r) for r in rows]
            if rows:
                cursor = rows[-1].id
                for message in messages:
                    yield message
                continue  # there may be more than one batch
            wait = heartbeat if until is None else max(0.0, min(heartbeat, _seconds_left(until)))
            try:
                await asyncio.wait_for(wake.wait(), wait)
            except TimeoutError:
                if until is None or _seconds_left(until) > 0:
                    yield ": heartbeat\n\n"


def _seconds_left(until: datetime) -> float:
    return (until - datetime.now(UTC)).total_seconds()


async def _still_logged_in(session: AsyncSession, user_id: str | None, until: datetime | None) -> bool:
    if until is not None and _seconds_left(until) <= 0:
        return False
    if user_id is None:
        return True
    user = await session.get(models.User, user_id)
    return user is not None and user.active
