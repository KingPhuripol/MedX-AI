"""The voice worker's real HTTP client (medx_voice.backend_client.BackendClient) against the real backend app.

The backend's own tests (test_voice.py) speak raw JSON; the worker's tests use a fake backend. This test puts the
two together: the worker's client sends its requests through httpx.ASGITransport into the backend, so a field
the client sends or reads that the backend doesn't agree with fails here. Needs Postgres. Synthetic data only.
"""

import asyncio
from datetime import datetime, timedelta

import httpx
import pytest
from medx_contracts.common import DataPolicy, Source, SourceKind
from medx_contracts.data import ClinicalText, IntakeFields, Speaker, TextKind, Utterance
from medx_contracts.examples import PATIENT
from medx_voice.backend_client import (
    AlreadyClaimed,
    BackendClient,
    LeaseLost,
    SessionBackend,
    Usage,
    item_id_for,
)
from pydantic import SecretStr

from medx_backend.api import voice as voice_api
from medx_backend.main import create_app

from .test_voice import SESSIONS, T0, TTL, at, claim, move, nurse, start, worker  # noqa: F401 - fixtures: at, worker, nurse  # noqa: F401


def build_item(session_id: str, record, *, available_at: datetime) -> ClinicalText:
    """The ClinicalText the way IntakeSession._build makes it (voice/src/medx_voice/session.py)."""
    return ClinicalText(
        item_id=item_id_for(session_id),
        patient_id=record.patient_id,
        available_at=available_at,
        source=Source(kind=SourceKind.VOICE_AGENT, record_id=session_id),
        data_policy=record.data_policy,
        kind=TextKind.INTAKE_CONVERSATION,
        language=record.language,
        text="Agent: What brings you in?\nPatient: A cough for three days.",
        utterances=[
            Utterance(speaker=Speaker.AGENT, text="What brings you in?", start_s=0.0, end_s=2.0),
            Utterance(speaker=Speaker.PATIENT, text="A cough for three days.", start_s=2.5, end_s=5.0),
        ],
        extracted=IntakeFields(chief_complaint="cough", onset="three days", symptoms=["cough"],
                               missing_fields=["allergies"]),
    )


def test_worker_client_against_the_real_backend(client, settings, nurse, worker, at, db_rows):  # noqa: F811
    token = worker["Authorization"].removeprefix("Bearer ")
    sid = start(client, nurse)["session_id"]
    other = start(client, nurse, patient_id=client.post(
        "/patients", json={"display_name": "Synthetic C"}, headers=nurse).json()["patient_id"])["session_id"]

    async def run() -> None:
        # A second app instance on the same database: the client's calls must run in this event loop.
        app = create_app(settings)
        app.dependency_overrides[voice_api.clock] = lambda: lambda: T0
        async with app.router.lifespan_context(app):
            http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), timeout=10)
            a = BackendClient("http://backend.test", SecretStr(token), http=http, max_attempts=1, backoff_s=0)
            b = BackendClient("http://backend.test", SecretStr(token), http=http, max_attempts=1, backoff_s=0)
            backend: SessionBackend = a
            try:
                record = await backend.read_session(sid)
                assert record.session_id == sid and record.patient_id == PATIENT
                assert record.data_policy == DataPolicy.LOCAL_ONLY
                assert record.room == f"medx-voice-{sid}" and record.speaker_identity == f"speaker-{sid}"
                assert record.expires_at == T0 + TTL

                assert await backend.claim(sid, "worker-a") == 1
                assert await backend.claim(sid, "worker-a") == 1  # the same worker again
                with pytest.raises(AlreadyClaimed):
                    await b.claim(sid, "worker-b")

                await backend.extracting(sid, 1, Usage(audio_seconds=12.5, asr_model="asr-test"))

                item = build_item(sid, record, available_at=T0 + timedelta(minutes=1))
                usage = Usage(llm_tokens_in=900, llm_tokens_out=300, llm_model="llm-test")
                first = await backend.finalize(sid, 1, item, usage=usage)
                assert first.status == "completed" and first.item_id == item_id_for(sid) and first.graph_id

                # A rebuilt body (new client time stamp) is the same call: the same committed result.
                again = build_item(sid, record, available_at=T0 + timedelta(minutes=9))
                assert await backend.finalize(sid, 1, again, usage=usage) == first

                with pytest.raises(LeaseLost):  # a stale generation is refused
                    await backend.finalize(sid, 2, item, usage=usage)

                # fail on another session
                assert await b.claim(other, "worker-b") == 1
                await b.fail(other, 1, "no_patient_speech", Usage(audio_seconds=3))
                await b.fail(other, 1, "no_patient_speech")  # a repeat is fine
                with pytest.raises(LeaseLost):
                    await b.fail(other, 5, "no_patient_speech")
            finally:
                await http.aclose()

    asyncio.run(run())

    [job] = db_rows("SELECT graph_id, stage FROM compile_jobs WHERE trigger_item_id = $1", item_id_for(sid))
    assert job["stage"] == "t1"
    assert db_rows("SELECT 1 FROM data_items WHERE item_id = $1", item_id_for(sid)) != []
    assert len(db_rows("SELECT 1 FROM compile_jobs")) == 1
    status = {r["session_id"]: r for r in db_rows("SELECT session_id, status, error, result_item_id FROM voice_sessions")}
    assert status[sid]["status"] == "completed" and status[sid]["result_item_id"] == item_id_for(sid)
    assert status[other]["status"] == "failed" and status[other]["error"] == "no_patient_speech"
    got = client.get(f"{SESSIONS}/{sid}", headers=nurse).json()
    assert got["status"] == "completed" and got["result_item_id"] == item_id_for(sid)
