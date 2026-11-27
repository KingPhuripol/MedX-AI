"""Live events (S1-R63): rows written with the change, NOTIFY, the SSE stream and the compile trigger.

The `/events` stream never ends, and TestClient waits for a response to finish, so the stream
tests drive `live.stream` directly, on the app's own event loop (`client.portal`).
"""

import asyncio
import json
import threading
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
from medx_contracts.api import Event, EventType
from medx_contracts.examples import PATIENT

from medx_backend import events, live, models

from .conftest import login
from .test_api import CP, nurse_reviews, shown, vitals

EVENT_COLUMNS = "type, patient_id, graph_id, node_id, item_id, session_id"


def event_rows(db_rows) -> list[dict]:
    return db_rows(f"SELECT {EVENT_COLUMNS} FROM events ORDER BY id")


def parse(message: str) -> tuple[int, str, Event]:
    fields = dict(line.split(": ", 1) for line in message.strip().splitlines())
    return int(fields["id"]), fields["event"], Event.model_validate_json(fields["data"])


async def add_event(app, patient_id: str, item_id: str) -> int:
    async with app.state.sessionmaker() as session:
        row = await events.record(session, EventType.ITEM_ADDED, patient_id=patient_id, item_id=item_id)
        await session.commit()
        return row.id


def new_patient(client, headers) -> str:
    return client.post("/patients", json={"display_name": "Synthetic B"}, headers=headers).json()["patient_id"]


# ---------------------------------------------------------------- written with the change


def test_new_item_writes_one_event(client, db_rows):
    nurse, pharmacist = login(client, "nurse-demo"), login(client, "pharmacist-demo")
    assert event_rows(db_rows) == []  # the seed writes none
    url = f"/patients/{PATIENT}/items"
    assert client.post(url, json=vitals(), headers=nurse).status_code == 201
    expected = {
        "type": "item_added", "patient_id": PATIENT, "graph_id": None, "node_id": None, "item_id": "it-v2",
        "session_id": None,
    }
    assert event_rows(db_rows) == [expected]

    # A repost, a conflict and a refused item write nothing.
    assert client.post(url, json=vitals(), headers=nurse).status_code == 201
    assert client.post(url, json=vitals(heart_rate=120), headers=nurse).status_code == 409
    order = {
        "data_type": "MedicationList", "item_id": "it-order", "patient_id": PATIENT,
        "available_at": "2026-11-12T09:00:00+07:00", "source": {"kind": "staff_entry"},
        "data_policy": "external_allowed", "list_kind": "new_order", "entries": [{"name": "Paracetamol"}],
    }
    assert client.post(url, json=order, headers=pharmacist).status_code == 403
    assert client.post(url, json=vitals("it-v3", patient_id="p-other"), headers=nurse).status_code == 422
    fake_file = {"uri": "s3://medx-test-files/nope", "sha256": "1" * 64}
    cxr = {
        "data_type": "CXRImage", "item_id": "it-cxr-x", "patient_id": PATIENT,
        "available_at": "2026-11-12T09:00:00+07:00", "source": {"kind": "staff_entry"},
        "data_policy": "external_allowed", "file": fake_file, "format": "png",
    }
    assert client.post(url, json=cxr, headers=nurse).json()["code"] == "unknown_file"
    assert event_rows(db_rows) == [expected]


def test_decision_writes_item_and_checkpoint_events(client, db_rows):
    nurse, doctor = login(client, "nurse-demo"), login(client, "doctor-demo")
    url = f"/checkpoints/{CP}/decision"
    body = {"reviews": nurse_reviews(shown(client, nurse))}
    assert client.post(url, json=body, headers=doctor).status_code == 403
    assert event_rows(db_rows) == []

    cr = client.post(url, json=body, headers=nurse).json()
    graph_id, node_id = CP.split(":")
    assert event_rows(db_rows) == [
        {"type": "item_added", "patient_id": PATIENT, "graph_id": None, "node_id": None, "item_id": cr["item_id"],
         "session_id": None},
        {"type": "checkpoint_decided", "patient_id": PATIENT, "graph_id": graph_id, "node_id": node_id,
         "item_id": cr["item_id"], "session_id": None},
    ]
    assert client.post(url, json=body, headers=nurse).status_code == 409
    assert len(event_rows(db_rows)) == 2


@pytest.mark.parametrize("sql", ["UPDATE events SET type = 'node_updated'", "DELETE FROM events"])
def test_events_are_append_only(client, raw_db, sql):
    nurse = login(client, "nurse-demo")
    client.post(f"/patients/{PATIENT}/items", json=vitals(), headers=nurse)
    with pytest.raises(asyncpg.RestrictViolationError, match="append-only"):
        raw_db(sql)


def test_executor_helpers_write_their_fields(client, db_rows):
    async def scenario():
        async with client.app.state.sessionmaker() as s:
            await events.graph_compiled(s, patient_id=PATIENT, graph_id="g1")
            await events.node_updated(s, patient_id=PATIENT, graph_id="g1", node_id="read_text")
            await events.checkpoint_waiting(s, patient_id=PATIENT, graph_id="g1", node_id="nurse_check")
            await events.voice_session_updated(s, patient_id=PATIENT, session_id="vs1")
            await s.commit()

    client.portal.call(scenario)
    rows = [{k: v for k, v in r.items() if v is not None} for r in event_rows(db_rows)]
    assert rows == [
        {"type": "graph_compiled", "patient_id": PATIENT, "graph_id": "g1"},
        {"type": "node_updated", "patient_id": PATIENT, "graph_id": "g1", "node_id": "read_text"},
        {"type": "checkpoint_waiting", "patient_id": PATIENT, "graph_id": "g1", "node_id": "nurse_check"},
        {"type": "voice_session_updated", "patient_id": PATIENT, "session_id": "vs1"},
    ]


# ---------------------------------------------------------------- compile trigger


def test_compile_trigger_runs_after_commit_for_new_items_only(client, db_rows):
    nurse = login(client, "nurse-demo")
    calls = []

    async def trigger(patient_id: str, item_id: str) -> None:
        # Called after commit: a separate session already sees the item.
        async with client.app.state.sessionmaker() as s:
            assert await events.newest_id(s) > 0
        calls.append((patient_id, item_id))

    client.app.state.compile_trigger = trigger
    url = f"/patients/{PATIENT}/items"
    assert client.post(url, json=vitals(), headers=nurse).json()["item_id"] == "it-v2"
    client.post(url, json=vitals(), headers=nurse)  # repost
    client.post(f"/checkpoints/{CP}/decision", json={"reviews": nurse_reviews(shown(client, nurse))}, headers=nurse)
    assert calls == [(PATIENT, "it-v2")]

    async def broken(patient_id: str, item_id: str) -> None:
        raise RuntimeError("compiler down")

    client.app.state.compile_trigger = broken
    assert client.post(url, json=vitals("it-v3"), headers=nurse).status_code == 201
    assert [r["item_id"] for r in event_rows(db_rows)][-1] == "it-v3"


# ---------------------------------------------------------------- the stream


def test_stream_delivers_an_item_posted_over_http(client):
    """End to end: POST an item -> event row -> NOTIFY -> the shared listener -> the stream."""
    nurse = login(client, "nurse-demo")
    app = client.app
    opened = threading.Event()

    async def listen() -> str:
        await asyncio.wait_for(app.state.events.listening.wait(), 5)
        # A long heartbeat, so only the NOTIFY can deliver the event in time.
        gen = live.stream(app.state.events, app.state.sessionmaker, heartbeat=60)
        try:
            assert (await anext(gen)).startswith(": connected\nretry: ")
            opened.set()
            return await asyncio.wait_for(anext(gen), 5)
        finally:
            await gen.aclose()

    future = client.portal.start_task_soon(listen)
    try:
        assert opened.wait(5)
        assert client.post(f"/patients/{PATIENT}/items", json=vitals(), headers=nurse).status_code == 201
        message = future.result(timeout=10)
    finally:
        future.cancel()
    event_id, kind, event = parse(message)
    assert event_id > 0 and kind == "item_added"
    assert (event.type, event.patient_id, event.item_id) == (EventType.ITEM_ADDED, PATIENT, "it-v2")


def test_stream_replays_after_last_event_id_and_filters_by_patient(client):
    other = new_patient(client, login(client, "nurse-demo"))
    app = client.app

    async def scenario():
        first = await add_event(app, PATIENT, "a")
        await add_event(app, other, "b")
        await add_event(app, PATIENT, "c")

        async def read(n: int, **kwargs) -> list[str]:
            gen = live.stream(app.state.events, app.state.sessionmaker, heartbeat=60, **kwargs)
            try:
                return [await asyncio.wait_for(anext(gen), 5) for _ in range(n)]
            finally:
                await gen.aclose()

        replay = await read(3, last_event_id=first)
        mine = await read(2, last_event_id=0, patient_id=PATIENT)
        future_id = await read(1, last_event_id=first + 1000)  # newer than anything stored: "now"
        return first, replay, mine, future_id

    first, replay, mine, future_id = client.portal.call(scenario)
    assert replay[0].startswith(": connected")
    assert [(parse(m)[0], parse(m)[2].item_id) for m in replay[1:]] == [(first + 1, "b"), (first + 2, "c")]
    assert [parse(m)[2].item_id for m in mine[1:]] == ["a"]  # "c" comes next; "b" is someone else's
    newest = first + 2
    assert future_id == [f": connected\nretry: {live.RETRY_MS}\nid: {newest}\n\n"]


def test_stream_sends_heartbeats(client):
    app = client.app

    async def scenario():
        gen = live.stream(app.state.events, app.state.sessionmaker, heartbeat=0.05)
        try:
            return [await asyncio.wait_for(anext(gen), 5) for _ in range(3)]
        finally:
            await gen.aclose()

    _, *beats = client.portal.call(scenario)
    assert beats == [": heartbeat\n\n", ": heartbeat\n\n"]
    assert app.state.events._waiters == set()  # closing the stream unsubscribed it


def test_stream_sends_its_starting_id_so_an_early_reconnect_misses_nothing(client):
    """Connect, drop before any event, an event commits, reconnect with the id from the first message."""
    app = client.app

    async def scenario():
        gen = live.stream(app.state.events, app.state.sessionmaker, heartbeat=60)
        opening = await anext(gen)
        await gen.aclose()
        missed = await add_event(app, PATIENT, "missed")
        resume = int(dict(line.split(": ", 1) for line in opening.splitlines() if line.startswith("id"))["id"])
        gen = live.stream(app.state.events, app.state.sessionmaker, heartbeat=60, last_event_id=resume)
        try:
            return missed, [await asyncio.wait_for(anext(gen), 5) for _ in range(2)]
        finally:
            await gen.aclose()

    missed, (_, message) = client.portal.call(scenario)
    assert parse(message)[0] == missed and parse(message)[2].item_id == "missed"


def test_stream_ends_when_the_user_is_deactivated_or_the_login_expires(client, raw_db):
    app = client.app

    async def deactivated():
        gen = live.stream(app.state.events, app.state.sessionmaker, heartbeat=60, user_id="nurse-demo")
        try:
            await anext(gen)
            await add_event(app, PATIENT, "before")
            first = await asyncio.wait_for(anext(gen), 5)
            async with app.state.sessionmaker() as s:
                (await s.get(models.User, "nurse-demo")).active = False
                await s.commit()
            await add_event(app, PATIENT, "after")
            rest = [m async for m in gen]
            return first, rest
        finally:
            await gen.aclose()

    first, rest = client.portal.call(deactivated)
    assert parse(first)[2].item_id == "before"
    assert rest == [": login ended\n\n"]  # "after" never reaches a deactivated user

    async def expired():
        until = datetime.now(UTC) + timedelta(seconds=0.2)
        gen = live.stream(app.state.events, app.state.sessionmaker, heartbeat=60, until=until)
        return [m async for m in gen]

    opening, ended = client.portal.call(expired)
    assert opening.startswith(": connected") and ended == ": login ended\n\n"


# ---------------------------------------------------------------- the endpoint


def test_events_endpoint(client, monkeypatch):
    nurse = login(client, "nurse-demo")
    assert client.get("/events").status_code == 401
    assert client.get("/events", params={"patient_id": "p-missing"}, headers=nurse).status_code == 404
    bad = client.get("/events", headers=nurse | {"Last-Event-ID": "abc"})
    assert bad.status_code == 422 and bad.json()["code"] == "validation_error"

    seen = {}

    async def finite(hub, sessionmaker, **kwargs):
        seen.update(kwargs)
        yield ": connected\n\n"

    monkeypatch.setattr(live, "stream", finite)
    r = client.get("/events", params={"patient_id": PATIENT}, headers=nurse | {"Last-Event-ID": "7"})
    assert r.status_code == 200 and r.text == ": connected\n\n"
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.headers["cache-control"] == "no-cache"
    until = seen.pop("until")
    assert seen == {"patient_id": PATIENT, "last_event_id": 7, "user_id": "nurse-demo", "workflow": False}
    assert client.get("/events", params={"workflow": "true"}, headers=nurse).status_code == 200
    assert seen["workflow"] is True
    assert timedelta(minutes=1) < until - datetime.now(UTC) <= timedelta(minutes=client.app.state.settings.jwt_ttl_minutes + 1)


def test_sse_message_is_one_event_per_block(client):
    nurse = login(client, "nurse-demo")
    client.post(f"/patients/{PATIENT}/items", json=vitals(), headers=nurse)

    async def scenario():
        async with client.app.state.sessionmaker() as s:
            [row] = await events.after(s, 0)
            return live.sse_message(row)

    message = client.portal.call(scenario)
    assert message.endswith("\n\n") and message.count("\n") == 4
    data = json.loads(message.split("data: ", 1)[1])
    assert set(data) == set(Event.model_fields) and data["item_id"] == "it-v2"
