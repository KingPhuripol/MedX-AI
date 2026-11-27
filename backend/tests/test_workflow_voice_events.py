"""Managed voice writes and the opt-in workflow SSE view."""

import asyncio
from contextlib import aclosing

from medx_contracts.api import EventType
from medx_contracts.examples import PATIENT

from medx_backend import events, live

from .conftest import login
from .test_events import add_event, new_patient, parse
from .test_managed_workflow import handoff, start_visit
from .test_runtime import make_runtime
from .test_voice import SESSIONS, claim, finalize, intake, move, worker  # noqa: F401


def test_workflow_events_are_opt_in_on_replay(client):
    app = client.app
    other = new_patient(client, login(client, "nurse-demo"))

    async def scenario():
        cursor = await add_event(app, PATIENT, "before")
        async with app.state.sessionmaker() as session:
            await events.workflow_updated(session, patient_id=other)
            row = await events.workflow_updated(session, patient_id=PATIENT)
            await session.commit()
            workflow_id = row.id
        after = await add_event(app, PATIENT, "after")

        async def read(count, **kwargs):
            async with aclosing(live.stream(
                app.state.events, app.state.sessionmaker, last_event_id=cursor, patient_id=PATIENT, **kwargs,
            )) as messages:
                await anext(messages)
                return [parse(await asyncio.wait_for(anext(messages), 5)) for _ in range(count)]

        legacy = await read(1)
        opted_in = await read(2, workflow=True)
        return workflow_id, after, legacy, opted_in

    workflow_id, after, legacy, opted_in = client.portal.call(scenario)
    assert [(id_, kind) for id_, kind, _ in legacy] == [(after, "item_added")]
    [update, item] = opted_in
    assert update[:2] == (workflow_id, "workflow_updated")
    assert update[2].type is EventType.WORKFLOW_UPDATED and update[2].patient_id == PATIENT
    assert item == legacy[0]


def test_voice_requires_explicit_managed_encounter_and_pins_finalize(client, worker, db_rows):  # noqa: F811
    nurse = login(client, "nurse-demo")
    patient_id = new_patient(client, nurse)
    visit = client.post(
        f"/patients/{patient_id}/encounters", headers=nurse, json={"command_id": "managed-voice-intake"},
    )
    assert visit.status_code == 201, visit.text
    encounter_id = visit.json()["encounter_id"]
    voice_url = f"/encounters/{encounter_id}/voice/sessions"
    handoff(client, make_runtime(client), nurse, patient_id, encounter_id)

    legacy = client.post(SESSIONS, headers=nurse, json={"patient_id": patient_id})
    assert (legacy.status_code, legacy.json()["code"]) == (409, "encounter_route_required")
    assert client.post(voice_url, headers=nurse, json={"language": "en"}).status_code == 422
    started = client.post(voice_url, headers=nurse, json={})
    assert started.status_code == 201, started.text
    session_id = started.json()["session_id"]
    assert claim(client, worker, session_id) == (200, {"generation": 1})
    assert move(client, worker, session_id, "extracting")[0] == 200
    blocked = client.post(f"/patients/{patient_id}/encounters", headers=nurse, json={
        "command_id": "rollover", "expected_current_encounter_id": encounter_id,
    })
    assert (blocked.status_code, blocked.json()["code"]) == (409, "active_voice_session")
    second = client.post(voice_url, headers=nurse, json={})
    assert (second.status_code, second.json()["code"]) == (409, "active_session_exists")
    item = intake(session_id, patient_id=patient_id)
    assert finalize(client, worker, session_id, {**item, "encounter_id": "enc-other"})[0] == 422
    response = finalize(client, worker, session_id, item)
    assert response[0] == 200, response[1]
    assert finalize(client, worker, session_id, item) == response
    workflow = client.get(f"/encounters/{encounter_id}/workflow", headers=nurse)
    assert workflow.status_code == 200, workflow.text
    [job] = db_rows("SELECT id, graph_id FROM compile_jobs WHERE trigger_item_id = $1", item["item_id"])
    assert response[1]["graph_id"] == job["graph_id"]
    assert any(
        task["kind"] == "t1_review" and task["compile_job_id"] == job["id"]
        for task in workflow.json()["work_items"]
    )
    assert db_rows("SELECT encounter_id FROM data_items WHERE item_id = $1", item["item_id"]) == [
        {"encounter_id": encounter_id}
    ]
    next_visit = start_visit(client, nurse, patient_id, command_id="rollover", prior=encounter_id)
    assert next_visit["encounter_id"] != encounter_id
    assert finalize(client, worker, session_id, item) == response
