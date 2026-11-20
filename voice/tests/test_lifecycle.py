"""Dispatch, authorization, the claim before side effects, duplicate dispatch, expiry, disconnect, the deadline
drain, lost responses and repeated finalization."""

from __future__ import annotations

import asyncio
import json
import logging
import time

import httpx
import pytest
from conftest import (
    BACKEND_URL,
    HANG,
    LIVEKIT_URL,
    PATIENT_ID,
    ROOM,
    SESSION_ID,
    SPEAKER,
    FakeBackend,
    FakeJob,
    FakeModel,
    FakeRoom,
    FakeTransport,
    make_gateway,
    make_session,
    session_info,
    settings,
    start_job,
)
from medx_contracts.common import DataPolicy
from medx_contracts.data import ClinicalText
from test_intake import ANSWERS, GOOD

from medx_voice.backend_client import (
    AlreadyClaimed,
    BackendClient,
    BackendError,
    LeaseLost,
    SessionConflict,
    item_id_for,
    safe_code,
)
from medx_voice.policy import DispatchError, SessionRecord, parse_dispatch
from medx_voice.session import Heard, Outcome, PatientLeft, StartError
from medx_voice.worker import ATTR_SESSION, check_dispatch, request


def metadata(**kw) -> str:
    body = {"session_id": SESSION_ID}
    body.update(kw)
    return json.dumps({k: v for k, v in body.items() if v is not None})


def good_model() -> FakeModel:
    return FakeModel([json.dumps(GOOD, ensure_ascii=False)])


# ---------------------------------------------------------------- dispatch: the session id only


def test_dispatch_names_the_session_room():
    assert check_dispatch(metadata(), ROOM, settings()) == SESSION_ID


@pytest.mark.parametrize("meta, room", [
    (metadata(), "medx-voice-vs-somebodyelse"),                       # another session's room
    (metadata(), "lobby"),                                            # not a voice room at all
    (None, ROOM),                                                     # no metadata
    ("not json", ROOM),
    ("[1]", ROOM),
    (metadata(session_id="../../x"), ROOM),
])
def test_dispatch_to_any_other_room_is_refused(meta, room):
    with pytest.raises(DispatchError):
        check_dispatch(meta, room, settings())


def test_dispatch_metadata_cannot_set_patient_policy_or_expiry():
    """Extra keys are ignored: the worker only takes the session id from the dispatch."""
    info = parse_dispatch(metadata(patient_id="p-other", data_policy="external_allowed",
                                   expires_at="2099-01-01T00:00:00Z", speaker_identity="intruder"), ROOM, "medx-voice-")
    assert info.model_dump() == {"session_id": SESSION_ID}


def test_record_without_a_policy_is_local_only():
    body = session_info().model_dump(mode="json")
    body["data_policy"] = None
    assert SessionRecord.model_validate(body).data_policy is DataPolicy.LOCAL_ONLY
    del body["data_policy"]
    assert SessionRecord.model_validate(body).data_policy is DataPolicy.LOCAL_ONLY


class FakeJobRequest:
    def __init__(self, meta: str | None, room: str) -> None:
        self.id = "AJ_test1"
        self.job = type("Job", (), {"metadata": meta, "id": "AJ_test1"})()
        self.room = type("Room", (), {"name": room})()
        self.accepted: dict | None = None
        self.rejected = False

    async def accept(self, **kw) -> None:
        self.accepted = kw

    async def reject(self, **kw) -> None:
        self.rejected = True


async def test_request_accepts_the_right_room_and_rejects_others():
    ok = FakeJobRequest(metadata(), ROOM)
    await request(ok)
    assert ok.accepted == {"name": "MedX intake", "identity": "medx-agent-AJ_test1",
                           "attributes": {ATTR_SESSION: SESSION_ID}}
    wrong = FakeJobRequest(metadata(), "medx-voice-vs-other")
    await request(wrong)
    assert wrong.rejected and wrong.accepted is None


# ---------------------------------------------------------------- read, authorize, claim, then side effects


async def test_job_reads_claims_then_connects_with_the_record():
    record = session_info(policy=DataPolicy.EXTERNAL_ALLOWED)
    backend = FakeBackend(record)
    transport = FakeTransport(list(ANSWERS))
    outcome, job = await start_job(transport, backend, gateway=make_gateway(good_model()))

    assert outcome is Outcome.COMPLETED
    paths = [(r.method, r.url.path.rsplit("/", 1)[-1]) for r in backend.requests]
    assert paths[:2] == [("GET", SESSION_ID), ("POST", "claim")]       # read, then claim, before anything else
    assert job.connected_with == record                                 # the backend's record, not the dispatch
    assert job.connected_with.speaker_identity == SPEAKER
    assert backend.claims == ["medx-agent-job-1"] and backend.generation == 1
    assert all(json.loads(r.content)["generation"] == 1 for r in backend.requests if r.method == "POST"
               and not r.url.path.endswith("/claim"))
    item = ClinicalText.model_validate(backend.items[item_id_for(SESSION_ID)])
    assert item.data_policy is DataPolicy.EXTERNAL_ALLOWED and item.patient_id == PATIENT_ID
    assert job.shutdowns == ["completed"]


@pytest.mark.parametrize("record, code", [
    (session_info(speaker=None), "no_speaker_identity"),                 # never "the first participant"
    (session_info(speaker="  "), "no_speaker_identity"),
    (session_info(room="medx-voice-vs-other"), "record_wrong_room"),
    (session_info(ttl_s=-1), "session_not_active"),                      # the backend reports it expired
    (session_info(status="completed"), "session_not_active"),
])
async def test_unauthorized_record_touches_nothing(record, code, caplog):
    backend = FakeBackend(record)
    transport = FakeTransport(list(ANSWERS))
    with caplog.at_level(logging.WARNING, logger="medx_voice.session"):
        outcome, job = await start_job(transport, backend)
    assert outcome is Outcome.REFUSED
    assert [r.method for r in backend.requests] == ["GET"]   # no claim, no status, no item
    assert job.connected_with is None and job.deleted == 0 and transport.room.closed == 0
    assert job.shutdowns == ["refused"]
    assert code in caplog.text


async def test_second_job_for_the_same_session_touches_nothing():
    room = FakeRoom()
    backend = FakeBackend()
    t1 = FakeTransport(list(ANSWERS), room=room, job="job-1")
    t2 = FakeTransport(list(ANSWERS), room=room, job="job-2")
    # job-1 holds the lease (its claim landed first); job-2 is the duplicate dispatch.
    assert await backend.client().claim(SESSION_ID, "medx-agent-job-1") == 1

    o2, j2 = await start_job(t2, backend, gateway=make_gateway(good_model()), worker="medx-agent-job-2")
    assert o2 is Outcome.DUPLICATE
    assert j2.connected_with is None                    # never joined: no subscription, no ASR
    assert t2.spoken == [] and j2.deleted == 0 and room.closed == 0
    assert j2.shutdowns == ["duplicate"]                # it disconnected itself
    assert backend.changes == [] and backend.items == {}

    o1, _j1 = await start_job(t1, backend, gateway=make_gateway(good_model()), worker="medx-agent-job-1")
    assert o1 is Outcome.COMPLETED                      # the holder's claim is idempotent: same generation
    assert room.closed == 1 and backend.generation == 1
    assert backend.statuses() == ["extracting", "completed"]
    assert backend.claims == ["medx-agent-job-1"]


def test_authorize_checks_expiry_room_and_speaker():
    from datetime import UTC, datetime, timedelta

    from medx_voice.policy import authorize

    record = session_info()
    now = datetime.now(UTC)
    authorize(record, SESSION_ID, ROOM, "medx-voice-", now)
    for args, code in [((record, SESSION_ID, ROOM, "medx-voice-", now + timedelta(hours=1)), "session_expired"),
                       ((record, "vs-other", ROOM, "medx-voice-", now), "record_wrong_session"),
                       ((record, SESSION_ID, ROOM, "other-", now), "record_wrong_room")]:
        with pytest.raises(DispatchError) as e:
            authorize(*args)
        assert e.value.code == code


async def test_stale_lease_cannot_overwrite():
    """A worker whose lease was taken over (server-side expiry) gets 409 on every write; nothing changes."""
    backend = FakeBackend()
    stale, _, _ = make_session(list(ANSWERS), backend=backend, gateway=make_gateway(good_model()))
    backend.expire_lease()
    newer = await backend.client().claim(SESSION_ID, "medx-agent-job-2")
    assert newer == 2
    assert await stale.run() is Outcome.CONFLICT
    assert backend.items == {} and backend.changes == []
    with pytest.raises(LeaseLost):
        await backend.client().fail(SESSION_ID, 1, "worker_error")
    with pytest.raises(AlreadyClaimed):
        await backend.client().claim(SESSION_ID, "medx-agent-job-3")


async def test_stt_unavailable_after_the_claim_reports_and_closes():
    backend = FakeBackend()
    transport = FakeTransport([])
    job = FakeJob(transport, start_error=StartError("stt_unavailable"))
    outcome, _ = await start_job(transport, backend, job=job)
    assert outcome is Outcome.FAILED
    assert backend.statuses() == ["failed"] and backend.error == "stt_unavailable"
    assert job.deleted == 1 and job.shutdowns == ["failed"]


# ---------------------------------------------------------------- expiry


async def test_expiry_closes_the_room_and_ends_the_job():
    info = session_info(ttl_s=0.4)
    backend = FakeBackend(info)
    transport = FakeTransport(["ปวดหัวค่ะ", HANG])
    session, _, _ = make_session([], info=info, backend=backend, transport=transport, turn_timeout_s=30)

    started = time.monotonic()
    assert await session.run() is Outcome.EXPIRED
    assert time.monotonic() - started < 2.0
    assert transport.room.closed == 1
    assert backend.changes == [] and backend.items == {}  # nothing reported after expires_at


async def test_conversation_stops_before_expiry_so_the_intake_is_kept():
    info = session_info(ttl_s=1.0)
    backend = FakeBackend(info)
    transport = FakeTransport(["ปวดหัวค่ะ", HANG])
    session, _, _ = make_session([], info=info, backend=backend, transport=transport, turn_timeout_s=30,
                                 expiry_margin_s=0.6, gateway=make_gateway(good_model()))

    assert await session.run() is Outcome.COMPLETED
    assert backend.statuses() == ["extracting", "completed"]
    assert transport.said()[-1] == "time_up"
    assert transport.room.closed == 1


async def test_deadline_drains_pending_speech_and_marks_the_partial():
    """The time budget cancels a turn mid-answer: finished speech the transport holds is kept as speech,
    the unfinished tail only as a marked partial."""
    transport = FakeTransport(["ปวดหัวค่ะ", HANG])
    transport.pending = Heard(final="เริ่มเมื่อวานค่ะ", partial="แล้วก็มีไข้")
    session, _, backend = make_session([], transport=transport, turn_timeout_s=30, time_budget_s=0.5,
                                       gateway=make_gateway(good_model()))
    assert await session.run() is Outcome.COMPLETED
    item = ClinicalText.model_validate(backend.items[item_id_for(SESSION_ID)])
    patient = [u.text for u in item.utterances if u.speaker == "patient"]
    assert patient == ["ปวดหัวค่ะ", "เริ่มเมื่อวานค่ะ", "[partial] แล้วก็มีไข้"]
    assert transport.said()[-1] == "time_up"


async def test_already_expired_session_is_not_run():
    info = session_info(ttl_s=-1)
    session, _transport, backend = make_session([], info=info)
    assert await session.run() is Outcome.EXPIRED
    assert backend.requests == []


# ---------------------------------------------------------------- disconnect


async def test_disconnect_mid_turn_keeps_what_was_said():
    transport = FakeTransport(["ปวดท้องด้านขวาล่างค่ะ", PatientLeft(Heard(final="เริ่มเป็น", partial="เมื่อ"))])
    session, _, backend = make_session([], transport=transport, gateway=make_gateway(good_model()))

    assert await session.run() is Outcome.COMPLETED
    item = ClinicalText.model_validate(backend.items[item_id_for(SESSION_ID)])
    assert [u.text for u in item.utterances if u.speaker == "patient"] == \
        ["ปวดท้องด้านขวาล่างค่ะ", "เริ่มเป็น", "[partial] เมื่อ"]
    assert backend.statuses() == ["extracting", "completed"]
    assert "closing" not in transport.said()  # nobody left to hear it
    assert transport.room.closed == 1


async def test_patient_who_rejoins_is_asked_again():
    transport = FakeTransport(["ปวดท้องค่ะ", PatientLeft(), "เมื่อวานค่ะ"], rejoin=True)
    session, _, _ = make_session([], transport=transport, max_turns=3)
    assert await session.run() is Outcome.COMPLETED
    assert transport.said()[:4] == ["greeting", "ask_chief_complaint", "ask_onset", "reask"]


async def test_disconnect_before_any_answer_fails_the_session():
    transport = FakeTransport([PatientLeft()])
    session, _, backend = make_session([], transport=transport)
    assert await session.run() is Outcome.FAILED
    assert backend.statuses() == ["failed"]
    assert backend.error == "patient_left_silent"


# ---------------------------------------------------------------- backend: retries and repeated finalization


async def test_lost_response_is_retried_idempotently():
    session, _, backend = make_session(list(ANSWERS), gateway=make_gateway(good_model()))
    finalize_path = f"/internal/voice/sessions/{SESSION_ID}/finalize"
    status_path = f"/internal/voice/sessions/{SESSION_ID}/status"
    backend.lose_once = {finalize_path, status_path}  # the first finalize and the first status change

    assert await session.run() is Outcome.COMPLETED

    posts = [r for r in backend.requests if r.url.path == finalize_path]
    assert len(posts) == 2 and posts[0].content == posts[1].content  # same bytes resent
    assert len(backend.items) == 1
    assert backend.statuses() == ["extracting", "completed"]  # the resent calls recorded nothing new


async def test_retries_give_up_and_never_retry_a_4xx():
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    backend = FakeBackend()
    client = backend.client()
    client._http = httpx.AsyncClient(transport=httpx.MockTransport(down), trust_env=False)
    with pytest.raises(BackendError, match="after 4 attempts"):
        await client.extracting(SESSION_ID, 1)

    calls = []

    def conflict(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(409, json={"detail": "patient อายุ 54 said ปวดหัว", "code": "bad_transition"})

    client._http = httpx.AsyncClient(transport=httpx.MockTransport(conflict), trust_env=False)
    with pytest.raises(SessionConflict) as e:
        await client.extracting(SESSION_ID, 1)
    assert len(calls) == 1
    assert "ปวดหัว" not in str(e.value) and "bad_transition" in str(e.value)  # code only, never `detail`


async def test_repeated_finalization_is_safe():
    model = good_model()
    session, _, backend = make_session(list(ANSWERS), gateway=make_gateway(model))
    assert await session.run() is Outcome.COMPLETED
    requests_before = len(backend.requests)

    assert await asyncio.gather(session.finalize(), session.finalize()) == [Outcome.COMPLETED] * 2
    assert len(backend.requests) == requests_before   # nothing new was sent
    assert len(model.requests) == 1                    # extraction ran once
    # The backend's finalize is idempotent too: the same call again returns the same committed result.
    again = await backend.client().finalize(SESSION_ID, 1, session._final.item)
    assert again.item_id == item_id_for(SESSION_ID) and again.status == "completed"
    assert backend.statuses() == ["extracting", "completed"]


async def test_finalization_retried_after_the_backend_was_down():
    model = good_model()
    session, _, backend = make_session(list(ANSWERS), gateway=make_gateway(model))
    real = backend._handle
    down = {"on": True}

    def flaky(request: httpx.Request) -> httpx.Response:
        if down["on"] and request.url.path.endswith("/finalize"):
            return httpx.Response(503, json={"detail": "down", "code": None})
        return real(request)

    backend._handle = flaky  # type: ignore[method-assign]
    assert await session.run() is Outcome.FAILED
    # The item could not be saved, so the worker reported the session failed rather than leaving it hanging.
    assert backend.statuses() == ["extracting", "failed"]
    down["on"] = False
    # A later finalize() reuses the built item: same id, same bytes; the session is already failed, so: conflict.
    assert await session.finalize() is Outcome.CONFLICT
    assert len(model.requests) == 1


# ---------------------------------------------------------------- logs


async def test_logs_hold_codes_not_transcript_text(caplog):
    secret_words = "ปวดท้องด้านขวาล่าง"
    model = FakeModel(["not json"])
    with caplog.at_level(logging.DEBUG):
        session, _, _backend = make_session(list(ANSWERS), gateway=make_gateway(model))
        assert await session.run() is Outcome.COMPLETED

        def boom(request: httpx.Request) -> httpx.Response:
            raise ValueError(f"leaked {secret_words}")

        crash, _, _ = make_session(list(ANSWERS), gateway=make_gateway(good_model()))
        crash.backend._http = httpx.AsyncClient(transport=httpx.MockTransport(boom), trust_env=False)
        assert await crash.run() is Outcome.FAILED
    assert secret_words not in caplog.text
    assert "ValueError" in caplog.text


def test_worker_options_use_explicit_dispatch():
    from pydantic import SecretStr

    from medx_voice.config import LiveKitSettings
    from medx_voice.worker import entrypoint, options

    lk = LiveKitSettings(url="ws://livekit.test:7880", api_key=SecretStr("k"), api_secret=SecretStr("s" * 32))
    opts = options(settings(agent_name="medx-intake-test"), lk)
    assert opts.agent_name == "medx-intake-test"
    assert opts.request_fnc is request and opts.entrypoint_fnc is entrypoint
    assert opts.ws_url == "ws://livekit.test:7880"


def test_startup_refuses_missing_livekit_keys_and_missing_asr():
    from pydantic import SecretStr

    from medx_voice.config import LiveKitSettings
    from medx_voice.worker import check_startup

    with pytest.raises(SystemExit, match="MEDX_LIVEKIT_API_KEY"):
        check_startup(settings(stt="text", service_token="mxs_x"), LiveKitSettings())
    lk = LiveKitSettings(api_key=SecretStr("k"), api_secret=SecretStr("s" * 32))
    check_startup(settings(stt="text", service_token="mxs_x"), lk)  # the base image's default works
    import importlib.util

    if importlib.util.find_spec("nemo") is None:
        with pytest.raises(SystemExit, match="asr extra"):
            check_startup(settings(stt="typhoon", service_token="mxs_x"), lk)


# ---------------------------------------------------------------- local_only egress: LiveKit and the backend


@pytest.mark.parametrize("urls, allowlist, code", [
    ((LIVEKIT_URL,), [BACKEND_URL], "livekit_url_not_allowlisted"),          # e.g. hosted LiveKit Cloud
    (("wss://medx.livekit.cloud",), [BACKEND_URL, LIVEKIT_URL], "livekit_url_not_allowlisted"),
    ((LIVEKIT_URL, "wss://medx.livekit.cloud"), [BACKEND_URL, LIVEKIT_URL], "livekit_url_not_allowlisted"),
    ((), [BACKEND_URL, LIVEKIT_URL], "livekit_url_not_allowlisted"),         # the room's URL is unknown
    ((LIVEKIT_URL,), [LIVEKIT_URL], "backend_url_not_allowlisted"),
    ((LIVEKIT_URL,), [], "livekit_url_not_allowlisted"),                     # empty allowlist: fail closed
])
async def test_local_only_refuses_livekit_or_backend_off_the_allowlist(urls, allowlist, code, caplog):
    backend = FakeBackend(session_info(policy=DataPolicy.LOCAL_ONLY))
    transport = FakeTransport(list(ANSWERS))
    job = FakeJob(transport, livekit_urls=urls)
    with caplog.at_level(logging.WARNING, logger="medx_voice.session"):
        outcome, job = await start_job(transport, backend, job=job, local_only_allowlist=allowlist)
    assert outcome is Outcome.REFUSED
    assert [r.method for r in backend.requests] == ["GET"]   # read only: no claim, no status, no item
    assert backend.status == "active" and backend.claims == []
    assert job.connected_with is None and job.deleted == 0 and transport.room.closed == 0
    assert code in caplog.text


async def test_external_allowed_session_needs_no_allowlist():
    backend = FakeBackend(session_info(policy=DataPolicy.EXTERNAL_ALLOWED))
    transport = FakeTransport(list(ANSWERS))
    job = FakeJob(transport, livekit_urls=("wss://medx.livekit.cloud",))
    outcome, job = await start_job(transport, backend, job=job, local_only_allowlist=[],
                                   gateway=make_gateway(good_model()))
    assert outcome is Outcome.COMPLETED and job.connected_with is not None


# ---------------------------------------------------------------- a lost `extracting` acknowledgement


class LostExtracting:
    """The backend client, but `extracting` loses its outcome: committed (or not), then the reply never comes
    (`hang`, until expires_at cuts it off) or the retries run out (BackendError)."""

    def __init__(self, inner: BackendClient, *, commit: bool, hang: bool) -> None:
        self.inner, self.commit, self.hang = inner, commit, hang

    def __getattr__(self, name: str):
        return getattr(self.inner, name)

    async def extracting(self, session_id, generation, usage=None) -> None:
        if self.commit:
            await self.inner.extracting(session_id, generation, usage=usage)
        if self.hang:
            await asyncio.Event().wait()
        raise BackendError("POST status failed after 4 attempts: ReadError")


@pytest.mark.parametrize("hang", [True, False])
async def test_committed_extracting_with_a_lost_reply_still_finalizes(hang):
    session, _, backend = make_session(list(ANSWERS), gateway=make_gateway(good_model()),
                                       info=session_info(ttl_s=0.8 if hang else 600))
    session.backend = LostExtracting(session.backend, commit=True, hang=hang)  # type: ignore[assignment]
    assert await session.run() is Outcome.COMPLETED
    assert backend.statuses() == ["extracting", "completed"]
    assert backend.result_item_id == item_id_for(SESSION_ID)


async def test_uncommitted_extracting_at_expiry_is_discarded():
    session, _, backend = make_session(list(ANSWERS), gateway=make_gateway(good_model()), info=session_info(ttl_s=0.8))
    session.backend = LostExtracting(session.backend, commit=False, hang=True)  # type: ignore[assignment]
    assert await session.run() is Outcome.EXPIRED
    assert backend.items == {} and backend.statuses() == []


async def test_extracting_under_another_generation_is_not_ours():
    session, _, backend = make_session(list(ANSWERS), gateway=make_gateway(good_model()))
    session.backend = LostExtracting(session.backend, commit=True, hang=False)  # type: ignore[assignment]
    backend.expire_lease()
    backend.generation, backend.holder = 2, "job-2"   # taken over: the status is extracting, but not ours
    backend.status = "extracting"
    assert await session.run() is Outcome.CONFLICT
    assert backend.items == {}


# ---------------------------------------------------------------- backend codes in logs


@pytest.mark.parametrize("code, logged", [
    ("stale_generation", "stale_generation"),
    ("patient Somchai said", "invalid_code"),
    ("Bad-Code", "invalid_code"),
    ("x" * 65, "invalid_code"),
    (42, "invalid_code"),
    (None, None),
])
def test_only_well_formed_backend_codes_are_kept(code, logged):
    assert BackendClient._code(httpx.Response(409, json={"detail": "x", "code": code})) == logged
    assert safe_code(code) == logged


async def test_a_malformed_backend_code_is_logged_as_invalid_code(caplog):
    class Odd(FakeBackend):
        def _handle(self, request):
            if request.url.path.endswith("/claim"):
                return httpx.Response(409, json={"detail": "x", "code": "ผู้ป่วย ปวดหัว"})
            return super()._handle(request)

    backend = Odd()
    with caplog.at_level(logging.WARNING, logger="medx_voice.session"):
        outcome, _ = await start_job(FakeTransport(list(ANSWERS)), backend)
    assert outcome is Outcome.REFUSED
    assert "invalid_code" in caplog.text and "ปวดหัว" not in caplog.text


# ---------------------------------------------------------------- after the conversation: stay in the room


async def test_extraction_and_finalize_run_before_the_room_is_closed():
    """Deleting the room ends the LiveKit job about 15 s later, so the closing line, stop listening, extraction
    and finalize all happen first; the room is closed last."""
    transport = FakeTransport(list(ANSWERS))
    session, _, backend = make_session([], transport=transport, gateway=make_gateway(good_model()))
    backend.on_finalize = lambda: transport.events.append(f"finalize(closed={transport.room.closed})")
    assert await session.run() is Outcome.COMPLETED
    tail = transport.events[-4:]
    assert tail == ["say:closing", "stop_listening", "finalize(closed=0)", "close_room"]
    assert transport.room.closed == 1


async def test_extraction_budget_comes_from_the_backends_deadline():
    """The worker reads `extracting_deadline` and stops extraction a reserve before it. Out of time, the transcript
    is still saved, every field empty and flagged extraction_failed and extraction_timeout."""

    class SlowGateway:
        calls = 0

        async def structured(self, *args, **kwargs):
            SlowGateway.calls += 1
            await asyncio.sleep(30)

    backend = FakeBackend()
    backend.extracting_s = 1.0  # the backend's deadline: 1 s after `extracting`
    session, transport, _ = make_session(list(ANSWERS), backend=backend, gateway=SlowGateway(),  # type: ignore[arg-type]
                                         extraction_save_reserve_s=0.5, extraction_fallback_s=60)
    started = time.monotonic()
    assert await session.run() is Outcome.COMPLETED
    assert time.monotonic() - started < 3.0  # not the Gateway's own 60 s per call
    assert SlowGateway.calls == 1
    [item] = backend.items.values()
    fields = item["extracted"]
    assert "extraction_failed" in fields["missing_fields"] and "extraction_timeout" in fields["missing_fields"]
    assert fields["chief_complaint"] is None and fields["allergies"] == []
    assert "patient:" in item["text"]  # the transcript is kept
    assert transport.room.closed == 1


async def test_no_time_left_skips_extraction_but_saves_the_transcript():
    model = good_model()
    backend = FakeBackend()
    backend.extracting_s = 0.1
    session, _, _ = make_session(list(ANSWERS), backend=backend, gateway=make_gateway(model),
                                 extraction_save_reserve_s=5.0)
    assert await session.run() is Outcome.COMPLETED
    assert model.requests == []
    [item] = backend.items.values()
    assert "extraction_timeout" in item["extracted"]["missing_fields"]


async def test_unreadable_deadline_falls_back_to_the_configured_budget():
    model = good_model()
    session, _, backend = make_session(list(ANSWERS), gateway=make_gateway(model), extraction_fallback_s=60)
    real = backend._handle

    def no_reads_after_extracting(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and backend.status == "extracting":
            return httpx.Response(404, json={"detail": "gone", "code": "not_found"})
        return real(request)

    backend._handle = no_reads_after_extracting  # type: ignore[method-assign]
    assert await session.run() is Outcome.COMPLETED
    assert len(model.requests) == 1
    [item] = backend.items.values()
    assert "extraction_timeout" not in item["extracted"]["missing_fields"]


async def test_intake_is_saved_in_the_sessions_encounter():
    info = session_info(encounter="enc-visit-7")
    session, _, backend = make_session(list(ANSWERS), info=info, gateway=make_gateway(good_model()))
    assert await session.run() is Outcome.COMPLETED
    [item] = backend.items.values()
    assert item["encounter_id"] == "enc-visit-7"
    record = await backend.client().read_session(SESSION_ID)
    assert record.encounter_id == "enc-visit-7" and record.extracting_deadline is not None


def test_worker_keeps_few_warm_processes_and_reports_its_load():
    import pickle

    from pydantic import SecretStr

    from medx_voice.config import LiveKitSettings
    from medx_voice.worker import options

    lk = LiveKitSettings(url="ws://livekit.test:7880", api_key=SecretStr("k"), api_secret=SecretStr("s" * 32))
    opts = options(settings(), lk)
    assert opts.num_idle_processes == 1 and opts.load_threshold == 1.0
    server = type("Server", (), {"active_jobs": []})()
    assert opts.load_fnc(server) == 0.0
    server.active_jobs = [object()]
    assert opts.load_fnc(server) == 0.5  # default MEDX_VOICE_MAX_JOBS=2
    server.active_jobs = [object()] * 3
    assert opts.load_fnc(server) == 1.0
    assert pickle.loads(pickle.dumps(opts.load_fnc))(server) == 1.0  # the options are sent to job processes

    opts = options(settings(num_idle_processes=0, max_jobs=4), lk)
    server.active_jobs = [object()]
    assert opts.num_idle_processes == 0 and opts.load_fnc(server) == 0.25
