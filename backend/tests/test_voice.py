"""Voice sessions (DESIGN.md C7, S1-R33), the worker's internal endpoints, the voice loop (sweep and
LiveKit outbox) and the voice usage log (S2-R46). Needs Postgres. LiveKit is faked with httpx.MockTransport."""

import asyncio
import json
import threading
import time
from datetime import UTC, datetime, timedelta

import asyncpg
import httpx
import jwt
import pytest
from medx_contracts.api import VoiceSession
from medx_contracts.examples import ENCOUNTER, PATIENT
from medx_graph import demo_profile
from sqlalchemy import text

from medx_backend import events, models, voice_lifecycle
from medx_backend.api import voice as voice_api
from medx_backend.config import Settings
from medx_backend.livekit_api import LiveKitError, LiveKitServer, http_url, local_only_allowed, make_livekit
from medx_backend.runtime import jobs
from medx_backend.runtime import voice as voice_runtime
from medx_backend.runtime.voice import VoiceLoop
from medx_backend.voice_tokens import DEV_SERVER_URL, DevMinter, LiveKitMinter, make_minter

from .conftest import _connect_args, login
from .test_api import recent
from .test_auth import cli

SESSIONS = "/voice/sessions"
INTERNAL = "/internal/voice/sessions"
USAGE = "/internal/voice/usage"
T0 = datetime(2026, 11, 17, 9, 0, tzinfo=UTC)
TTL = timedelta(minutes=15)
EXTRACTING = timedelta(seconds=120)
SECRET = "lk-test-secret-" + "s" * 32


@pytest.fixture
def at(client):
    """Set the time the voice endpoints see: `at(T0 + timedelta(minutes=5))`."""

    current = [T0]

    def set_time(when: datetime) -> None:
        current[0] = when

    client.app.dependency_overrides[voice_api.clock] = lambda: lambda: current[0]
    yield set_time
    client.app.dependency_overrides.pop(voice_api.clock, None)


@pytest.fixture
def worker(client, settings, capsys) -> dict[str, str]:
    """The Voice Agent worker: a voice_agent service account named voice-test, with every voice scope."""
    code, out, err = cli(capsys, settings, "create-service", "--name", "voice-test", "--kind", "voice_agent")
    assert code == 0, err
    return {"Authorization": f"Bearer {out.strip()}"}


@pytest.fixture
def nurse(client):
    return login(client, "nurse-demo")


def start(client, headers, patient_id: str = PATIENT) -> dict:
    r = client.post(SESSIONS, json={"patient_id": patient_id}, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


def claim(client, worker, session_id: str, worker_id: str = "worker-a") -> tuple[int, dict]:
    r = client.post(f"{INTERNAL}/{session_id}/claim", json={"worker_id": worker_id}, headers=worker)
    return r.status_code, r.json()


def move(client, headers, session_id: str, status: str, generation: int = 1, **body) -> tuple[int, dict]:
    r = client.post(f"{INTERNAL}/{session_id}/status", json={"status": status, "generation": generation, **body},
                    headers=headers)
    return r.status_code, r.json()


def fail(client, headers, session_id: str, code: str = "no_speech", generation: int = 1, **body) -> tuple[int, dict]:
    r = client.post(f"{INTERNAL}/{session_id}/fail", json={"generation": generation, "code": code, **body},
                    headers=headers)
    return r.status_code, r.json()


def intake(session_id: str, item_id: str | None = None, *, policy: str | None = "local_only", **extra) -> dict:
    """The worker's ClinicalText for a session."""
    item = {
        "data_type": "ClinicalText",
        "item_id": item_id or f"{session_id}-intake",
        "patient_id": PATIENT,
        "available_at": "2026-11-17T09:04:00+00:00",  # live entry: the server replaces this
        "event_time": "2026-11-17T09:03:00+00:00",
        "source": {"kind": "voice_agent", "record_id": session_id},
        "kind": "intake_conversation",
        "text": "Synthetic intake: cough for three days.",
        **extra,
    }
    if policy is not None:
        item["data_policy"] = policy
    return item


def finalize(client, headers, session_id: str, item: dict, generation: int = 1, **body) -> tuple[int, dict]:
    r = client.post(f"{INTERNAL}/{session_id}/finalize", json={"generation": generation, "item": item, **body},
                    headers=headers)
    return r.status_code, r.json()


def ready(client, nurse, worker, patient_id: str = PATIENT) -> str:
    """A session that is claimed (generation 1) and extracting."""
    s = start(client, nurse, patient_id)["session_id"]
    assert claim(client, worker, s) == (200, {"generation": 1})
    assert move(client, worker, s, "extracting")[0] == 200
    return s


def voice_events(db_rows) -> list[str]:
    return [r["session_id"] for r in db_rows("SELECT session_id FROM events WHERE type = 'voice_session_updated'")]


def usage_rows(db_rows) -> list[tuple[str, str | None]]:
    return [(r["event"], r["actor"]) for r in db_rows("SELECT event, actor FROM voice_usage ORDER BY id")]


def outbox(db_rows, session_id: str | None = None) -> list[dict]:
    q = "SELECT kind, session_id, room, request_id, status, attempts, error, dispatch_id FROM voice_outbox"
    if session_id is None:
        return db_rows(q + " ORDER BY id")
    return db_rows(q + " WHERE session_id = $1 ORDER BY id", session_id)


def other_patient(client, nurse) -> str:
    return client.post("/patients", json={"display_name": "Synthetic C"}, headers=nurse).json()["patient_id"]


# ---------------------------------------------------------------- a fake LiveKit server API


class FakeLiveKit:
    """LiveKit's Twirp API on an httpx.MockTransport. `script[method]` is a list of what the next calls do:
    "timeout_after" (CreateDispatch is made, then the answer is lost), "connect_error" (nothing reaches
    the server), an HTTP status to answer with (Twirp code `error`), or (status, Twirp code).

    A room exists once CreateRoom (or a CreateDispatch) made it. ListDispatch on a room that doesn't
    exist answers as LiveKit does: Twirp `not_found`, HTTP 404. ListRooms lists the rooms asked for that
    exist. An unknown method is Twirp `bad_route`, also HTTP 404."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict, dict]] = []
        self.urls: list[httpx.URL] = []
        self.dispatches: list[dict] = []
        self.rooms: set[str] = set()
        self.script: dict[str, list] = {}

    def methods(self) -> list[str]:
        return [m for m, _, _ in self.calls]

    def handler(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content)
        self.calls.append((method, body, dict(request.headers)))
        self.urls.append(request.url)
        todo = self.script.get(method) or []
        action = todo.pop(0) if todo else None
        if action == "connect_error":
            raise httpx.ConnectError("refused", request=request)
        if isinstance(action, int):
            return httpx.Response(action, json={"code": "error", "msg": "scripted"})
        if isinstance(action, tuple):  # (status, Twirp code); no code: a proxy's plain-text answer
            if action[1] is None:
                return httpx.Response(action[0], text="gateway timeout")
            return httpx.Response(action[0], json={"code": action[1], "msg": "scripted"})
        if method == "CreateRoom":
            self.rooms.add(body["name"])
            return httpx.Response(200, json={"name": body["name"], "sid": "RM_1"})
        if method == "ListRooms":
            return httpx.Response(200, json={"rooms": [{"name": n} for n in sorted(self.rooms)
                                                       if n in body.get("names", [])]})
        if method == "CreateDispatch":
            made = {"id": f"AD_{len(self.dispatches) + 1}", **body}
            self.dispatches.append(made)
            self.rooms.add(body["room"])
            if action == "timeout_after":
                raise httpx.ReadTimeout("answer lost", request=request)
            return httpx.Response(200, json=made)
        if method == "ListDispatch":
            if body["room"] not in self.rooms:
                return httpx.Response(404, json={"code": "not_found", "msg": "requested room does not exist"})
            return httpx.Response(200, json={"agent_dispatches": [d for d in self.dispatches
                                                                  if d["room"] == body["room"]]})
        if method == "DeleteRoom":
            self.rooms.discard(body["room"])
            return httpx.Response(200, json={})
        return httpx.Response(404, json={"code": "bad_route"})

    def server(self) -> LiveKitServer:
        transport = httpx.MockTransport(self.handler)
        return LiveKitServer("wss://lk.example.test", "APIkey123", SECRET, client=httpx.AsyncClient(transport=transport))


class Loop:
    """A VoiceLoop on the app's sessionmaker, driven on the app's event loop, with its own clock."""

    def __init__(self, client, livekit: FakeLiveKit | None, now: datetime = T0 + timedelta(seconds=1),
                 local_only_allowed: bool = True) -> None:
        self.client = client
        self.now = now
        self.loop = VoiceLoop(client.app.state.sessionmaker, livekit.server() if livekit else None,
                              clock=lambda: self.now, local_only_allowed=local_only_allowed)

    def tick(self, now: datetime | None = None):
        if now is not None:
            self.now = now
        return self.client.portal.call(self.loop.tick)


def grants(headers: dict) -> dict:
    token = headers["authorization"].removeprefix("Bearer ")
    claims = jwt.decode(token, SECRET, algorithms=["HS256"])
    assert claims["iss"] == "APIkey123"
    return claims["video"]


# ---------------------------------------------------------------- staff: create, list, get


def test_create_list_get(client, nurse, at, db_rows):
    s = start(client, nurse)
    sid = s["session_id"]
    VoiceSession.model_validate(s)
    assert set(s) == {"session_id", "patient_id", "mode", "status", "server_url", "token", "expires_at",
                      "result_item_id", "error", "joinable"}
    assert s["status"] == "active" and s["patient_id"] == PATIENT and s["mode"] == "cascade"
    assert s["server_url"] == DEV_SERVER_URL
    assert s["token"] == f"dev-fake-token.medx-voice-{sid}.speaker-{sid}.publish"
    assert s["joinable"]
    assert datetime.fromisoformat(s["expires_at"]) == T0 + TTL

    listed = client.get(SESSIONS, params={"patient_id": PATIENT}, headers=nurse).json()
    assert [x["session_id"] for x in listed] == [sid] and listed[0]["token"].endswith(f"speaker-{sid}.publish")
    got = client.get(f"{SESSIONS}/{sid}", headers=login(client, "doctor-demo")).json()
    assert got["status"] == "active" and ".observer-doctor-demo-" in got["token"] and got["token"].endswith(".subscribe")
    status_only = client.get(f"{SESSIONS}/{sid}", params={"include_token": False}, headers=nurse).json()
    listed_without_tokens = client.get(SESSIONS, params={"patient_id": PATIENT, "include_token": False}, headers=nurse).json()
    assert status_only["joinable"] and status_only["token"] is None
    assert listed_without_tokens == [status_only]

    [row] = db_rows("SELECT patient_id, mode, language, status, created_by, ended_at, data_policy, speaker_identity, "
                    "generation, worker_id, extracting_deadline, encounter_id FROM voice_sessions")
    assert row == {"patient_id": PATIENT, "mode": "cascade", "language": "th", "status": "active",
                   "created_by": "nurse-demo", "ended_at": None, "data_policy": "local_only",
                   "speaker_identity": f"speaker-{sid}", "generation": 0, "worker_id": None,
                   "extracting_deadline": None, "encounter_id": ENCOUNTER}
    assert usage_rows(db_rows) == [("minted", "nurse-demo"), ("minted", "nurse-demo"), ("minted", "doctor-demo")]
    assert voice_events(db_rows) == [sid]
    [entry] = db_rows("SELECT actor_id, target_id FROM audit_log WHERE action = 'voice_session_created'")
    assert entry == {"actor_id": "nurse-demo", "target_id": sid}


def test_unknown_patient_or_session_is_404(client, nurse, at):
    assert client.post(SESSIONS, json={"patient_id": "p-nope"}, headers=nurse).status_code == 404
    assert client.get(SESSIONS, params={"patient_id": "p-nope"}, headers=nurse).status_code == 404
    assert client.get(f"{SESSIONS}/vs-nope", headers=nurse).status_code == 404
    assert client.get(SESSIONS, params={"patient_id": PATIENT}, headers=nurse).json() == []


def test_list_is_newest_first(client, nurse, at, worker):
    first = start(client, nurse)["session_id"]
    claim(client, worker, first)
    fail(client, worker, first, "microphone_lost")
    at(T0 + timedelta(minutes=1))
    second = start(client, nurse)["session_id"]
    listed = client.get(SESSIONS, params={"patient_id": PATIENT}, headers=nurse).json()
    assert [x["session_id"] for x in listed] == [second, first]
    assert [x["token"] is not None for x in listed] == [True, False]


def test_second_active_session_is_409_and_names_the_first(client, nurse, at, db_rows):
    s = start(client, nurse)
    r = client.post(SESSIONS, json={"patient_id": PATIENT, "mode": "realtime"}, headers=login(client, "doctor-demo"))
    assert r.status_code == 409 and r.json()["code"] == "active_session_exists"
    assert s["session_id"] in r.json()["detail"]
    assert len(db_rows("SELECT 1 FROM voice_sessions")) == 1
    assert len(outbox(db_rows)) == 1  # the refused create queued nothing
    start(client, nurse, other_patient(client, nurse))  # another patient is fine


def test_database_allows_one_active_session_per_patient(client, nurse, at, raw_db):
    start(client, nurse)
    insert = (
        "INSERT INTO voice_sessions (session_id, patient_id, mode, language, status, created_by, created_at, "
        "expires_at, speaker_identity) VALUES ($1, $2, 'cascade', 'th', $3, 'nurse-demo', now(), now(), 'speaker-x')"
    )
    with pytest.raises(asyncpg.UniqueViolationError, match="uq_voice_sessions_one_active"):
        raw_db(insert, "vs-raw-1", PATIENT, "active")
    raw_db(insert, "vs-raw-2", PATIENT, "expired")  # only active sessions count
    with pytest.raises(asyncpg.CheckViolationError):
        raw_db(insert, "vs-raw-3", PATIENT, "completed")  # completed needs result_item_id
    with pytest.raises(asyncpg.CheckViolationError, match="extracting_has_deadline"):
        raw_db(insert, "vs-raw-4", PATIENT, "extracting")


def test_bad_request_body_is_422(client, nurse, at):
    for body in ({"patient_id": PATIENT, "mode": "telepathy"}, {"patient_id": PATIENT, "language": "x" * 33}, {}):
        assert client.post(SESSIONS, json=body, headers=nurse).status_code == 422


# ---------------------------------------------------------------- stored data policy


def test_policy_is_local_only_by_default(client, nurse, at, worker):
    s = start(client, nurse)["session_id"]
    assert client.get(f"{INTERNAL}/{s}", headers=worker).json()["data_policy"] == "local_only"


@pytest.mark.parametrize("missing", [None, "flag", "setting", "environment"])
def test_policy_is_external_only_with_all_three_conditions(client, nurse, at, worker, raw_db, monkeypatch, missing):
    update = {"voice_external_speech": missing != "setting"}
    if missing == "environment":
        update["environment"] = "production"  # config.py refuses this pair at startup; the endpoint checks again
    monkeypatch.setattr(client.app.state, "settings", client.app.state.settings.model_copy(update=update))
    if missing == "flag":
        raw_db("UPDATE patients SET external_speech_ok = false WHERE patient_id = $1", PATIENT)
    s = start(client, nurse)["session_id"]
    expected = "external_allowed" if missing is None else "local_only"
    assert client.get(f"{INTERNAL}/{s}", headers=worker).json()["data_policy"] == expected


def test_synthetic_label_does_not_allow_external_speech(client, nurse, at, worker, monkeypatch, db_rows):
    """POST /patients marks every patient synthetic, de-identified ones included: that isn't enough."""
    monkeypatch.setattr(client.app.state, "settings",
                        client.app.state.settings.model_copy(update={"voice_external_speech": True}))
    p = other_patient(client, nurse)
    assert client.get(f"/patients/{p}", headers=nurse).json()["synthetic"] is True
    assert db_rows("SELECT external_speech_ok FROM patients WHERE patient_id = $1", p) == [
        {"external_speech_ok": False}]
    assert db_rows("SELECT external_speech_ok FROM patients WHERE patient_id = $1", PATIENT) == [
        {"external_speech_ok": True}]  # the seed's role-play patient
    s = start(client, nurse, p)["session_id"]
    assert client.get(f"{INTERNAL}/{s}", headers=worker).json()["data_policy"] == "local_only"


def test_admin_allows_external_speech_after_confirmation(client, nurse, at, worker, settings, capsys, monkeypatch,
                                                         db_rows):
    monkeypatch.setattr(client.app.state, "settings",
                        client.app.state.settings.model_copy(update={"voice_external_speech": True}))
    p = other_patient(client, nurse)
    code, _, err = cli(capsys, settings, "allow-external-speech", p, stdin="yes\n", monkeypatch=monkeypatch)
    assert code == 1 and "not confirmed" in err
    assert cli(capsys, settings, "allow-external-speech", "p-nope", stdin="p-nope\n", monkeypatch=monkeypatch)[0] == 1
    assert db_rows("SELECT external_speech_ok FROM patients WHERE patient_id = $1", p) == [
        {"external_speech_ok": False}]

    code, out, err = cli(capsys, settings, "allow-external-speech", p, stdin=f"{p}\n", monkeypatch=monkeypatch)
    assert code == 0, err
    assert "Type the patient id to confirm" in err and "now allows" in out
    [entry] = db_rows("SELECT actor_id, patient_id, target_id, detail FROM audit_log "
                      "WHERE action = 'patient_external_speech_allowed'")
    assert entry["actor_id"] is None and entry["patient_id"] == p and entry["target_id"] == p
    assert '"via": "admin_cli"' in entry["detail"]
    s = start(client, nurse, p)["session_id"]
    assert client.get(f"{INTERNAL}/{s}", headers=worker).json()["data_policy"] == "external_allowed"

    assert cli(capsys, settings, "deny-external-speech", p)[0] == 0
    assert db_rows("SELECT external_speech_ok FROM patients WHERE patient_id = $1", p) == [
        {"external_speech_ok": False}]
    assert len(db_rows("SELECT 1 FROM audit_log WHERE action = 'patient_external_speech_denied'")) == 1


def test_external_speech_setting_is_refused_outside_dev_and_staging():
    Settings(voice_external_speech=True)
    Settings(environment="staging", jwt_secret="x" * 32, voice_external_speech=True, **LIVEKIT)
    with pytest.raises(ValueError, match="MEDX_VOICE_EXTERNAL_SPEECH"):
        Settings(environment="production", jwt_secret="x" * 32, voice_external_speech=True, **LIVEKIT)
    assert Settings().voice_agent_name == "medx-intake" and Settings().voice_extracting_seconds == 120


def test_saved_item_is_never_less_strict_than_the_session(client, nurse, at, worker, db_rows):
    s = ready(client, nurse, worker)
    for policy in ("external_allowed", None):  # None: a voice_agent item would default to external_allowed (C9)
        code, body = finalize(client, worker, s, intake(s, policy=policy))
        assert (code, body["code"]) == (422, "policy_too_open")
    assert db_rows("SELECT 1 FROM data_items WHERE item_id LIKE 'vs-%'") == []


def test_external_session_may_save_a_stricter_item(client, nurse, at, worker, monkeypatch, db_rows):
    settings = client.app.state.settings.model_copy(update={"voice_external_speech": True})
    monkeypatch.setattr(client.app.state, "settings", settings)
    s = ready(client, nurse, worker)
    assert finalize(client, worker, s, intake(s, policy="local_only"))[0] == 200
    [row] = db_rows("SELECT data_policy FROM data_items WHERE item_id = $1", f"{s}-intake")
    assert row == {"data_policy": "local_only"}


# ---------------------------------------------------------------- tokens: speaker and observer


def test_speaker_and_observer_grants(client, nurse, worker, at, db_rows):
    client.app.state.token_minter = LiveKitMinter("wss://lk.example.test", "APIkey123", SECRET, local_only_allowed=True)
    s = start(client, nurse)
    sid, room = s["session_id"], f"medx-voice-{s['session_id']}"
    assert s["server_url"] == "wss://lk.example.test"

    def claims(token: str) -> dict:
        return jwt.decode(token, SECRET, algorithms=["HS256"], options={"verify_nbf": False, "verify_exp": False})

    assert s["token"] is None
    assert client.get(f"{SESSIONS}/{sid}", headers=nurse).json()["token"] is None
    Loop(client, FakeLiveKit()).tick()
    assert voice_events(db_rows) == [sid]
    assert client.get(f"{SESSIONS}/{sid}", headers=nurse).json()["token"] is None
    assert claim(client, worker, sid)[0] == 200
    assert claim(client, worker, sid)[0] == 200  # replay does not notify twice
    assert voice_events(db_rows) == [sid, sid]  # created, then ready to join
    s = client.get(f"{SESSIONS}/{sid}", headers=nurse).json()
    speaker = claims(s["token"])
    assert speaker == {
        "iss": "APIkey123", "sub": f"speaker-{sid}", "nbf": int(T0.timestamp()), "exp": int((T0 + TTL).timestamp()),
        "video": {"roomJoin": True, "room": room, "canSubscribe": True, "canPublish": True, "canPublishData": True,
                  "canPublishSources": ["microphone"]},  # the microphone only: no camera, no screen share
    }
    again = claims(client.get(f"{SESSIONS}/{sid}", headers=nurse).json()["token"])  # the creator, after a reload
    assert again["sub"] == f"speaker-{sid}" and again["video"]["canPublish"] is True

    doctor = login(client, "doctor-demo")
    observers = [claims(client.get(f"{SESSIONS}/{sid}", headers=doctor).json()["token"]) for _ in range(2)]
    for o in observers:
        assert o["sub"].startswith("observer-doctor-demo-")
        assert o["video"] == {"roomJoin": True, "room": room, "canSubscribe": True, "canPublish": False,
                              "canPublishData": False}
    assert observers[0]["sub"] != observers[1]["sub"]  # two tabs don't take each other's place
    with pytest.raises(jwt.InvalidSignatureError):
        jwt.decode(s["token"], "another-secret-" + "x" * 32, algorithms=["HS256"], options={"verify_exp": False})
    assert db_rows("SELECT speaker_identity FROM voice_sessions") == [{"speaker_identity": f"speaker-{sid}"}]


LIVEKIT = {"livekit_url": "wss://lk.example.test", "livekit_api_key": "key", "livekit_api_secret": "s" * 32}


def test_minter_choice_and_dev_minter_refused_outside_dev():
    assert isinstance(make_minter(Settings()), DevMinter)
    assert isinstance(make_minter(Settings(**LIVEKIT)), LiveKitMinter)
    with pytest.raises(ValueError, match="MEDX_LIVEKIT_URL"):
        Settings(environment="production", jwt_secret="x" * 32)
    with pytest.raises(ValueError, match="or none"):
        Settings(livekit_url="wss://lk.example.test")
    Settings(environment="production", jwt_secret="x" * 32, **LIVEKIT)
    with pytest.raises(ValueError, match="only for MEDX_ENVIRONMENT=dev"):
        make_minter(Settings.model_construct(environment="production"))


# ---------------------------------------------------------------- the worker: read and claim


def test_worker_reads_a_token_free_record(client, nurse, at, worker):
    s = start(client, nurse)["session_id"]
    got = client.get(f"{INTERNAL}/{s}", headers=worker).json()
    assert got == {
        "session_id": s, "patient_id": PATIENT, "status": "active", "data_policy": "local_only",
        "expires_at": (T0 + TTL).isoformat().replace("+00:00", "Z"), "room": f"medx-voice-{s}",
        "speaker_identity": f"speaker-{s}", "generation": 0, "extracting_deadline": None, "language": "th",
        "mode": "cascade", "encounter_id": ENCOUNTER,
    }
    assert client.get(f"{INTERNAL}/vs-nope", headers=worker).status_code == 404
    r = client.get(f"{INTERNAL}/{s}", headers=nurse)
    assert r.status_code == 403 and r.json()["code"] == "service_only"


def test_claim_lease_and_generation(client, nurse, at, worker, db_rows):
    s = start(client, nurse)["session_id"]
    assert move(client, worker, s, "extracting")[1]["code"] == "stale_generation"  # not claimed yet
    assert claim(client, worker, s) == (200, {"generation": 1})
    assert claim(client, worker, s) == (200, {"generation": 1})  # the same worker again
    code, body = claim(client, worker, s, "worker-b")
    assert (code, body["code"]) == (409, "already_claimed")
    assert client.get(f"{INTERNAL}/{s}", headers=worker).json()["generation"] == 1

    for generation in (2, 7):
        assert move(client, worker, s, "extracting", generation=generation)[1]["code"] == "stale_generation"
        assert fail(client, worker, s, generation=generation)[1]["code"] == "stale_generation"
        assert finalize(client, worker, s, intake(s), generation=generation)[1]["code"] == "stale_generation"
    assert db_rows("SELECT status, worker_id, generation FROM voice_sessions") == [
        {"status": "active", "worker_id": "worker-a", "generation": 1}]
    [entry] = db_rows("SELECT actor_id, detail FROM audit_log WHERE action = 'voice_session_claimed'")
    assert '"worker_id": "worker-a"' in entry["detail"]

    assert move(client, worker, s, "extracting")[0] == 200
    code, body = claim(client, worker, s)  # only an active session can be claimed
    assert (code, body["code"]) == (409, "session_not_active")


def test_writes_must_come_from_the_claiming_service(client, nurse, at, worker, settings, capsys, db_rows):
    code, out, err = cli(capsys, settings, "create-service", "--name", "voice-other", "--kind", "voice_agent")
    assert code == 0, err
    other = {"Authorization": f"Bearer {out.strip()}"}  # every voice scope, and it knows the generation
    s = start(client, nurse)["session_id"]
    assert claim(client, worker, s) == (200, {"generation": 1})
    [row] = db_rows("SELECT v.worker_service_id, a.name FROM voice_sessions v "
                    "JOIN service_accounts a ON a.service_id = v.worker_service_id")
    assert row["name"] == "voice-test"

    code, body = claim(client, other, s)  # the same worker_id from another account
    assert (code, body["code"]) == (409, "already_claimed")
    assert move(client, other, s, "extracting")[1]["code"] == "stale_generation"
    assert fail(client, other, s)[1]["code"] == "stale_generation"
    assert finalize(client, other, s, intake(s))[1]["code"] == "stale_generation"
    assert db_rows("SELECT status, generation FROM voice_sessions") == [{"status": "active", "generation": 1}]
    assert db_rows("SELECT 1 FROM data_items WHERE item_id = $1", f"{s}-intake") == []

    assert move(client, worker, s, "extracting")[0] == 200  # the claimant still can
    assert finalize(client, worker, s, intake(s))[0] == 200
    assert finalize(client, other, s, intake(s))[1]["code"] == "stale_generation"  # not even a replay


def test_claim_after_expiry_is_refused(client, nurse, at, worker, db_rows):
    s = start(client, nurse)["session_id"]
    at(T0 + TTL)
    code, body = claim(client, worker, s)
    assert (code, body["code"]) == (409, "session_not_active")
    assert db_rows("SELECT status FROM voice_sessions") == [{"status": "expired"}]  # the expiry is kept


@pytest.mark.parametrize("body", [{}, {"worker_id": ""}, {"worker_id": "has space"}, {"worker_id": "w", "x": 1}])
def test_bad_claim_body_is_422(client, nurse, at, worker, body):
    s = start(client, nurse)["session_id"]
    assert client.post(f"{INTERNAL}/{s}/claim", json=body, headers=worker).status_code == 422


# ---------------------------------------------------------------- expiry


def test_active_session_expires_lazily_on_read(client, nurse, at, db_rows):
    s = start(client, nurse)
    at(T0 + TTL - timedelta(seconds=1))
    assert client.get(f"{SESSIONS}/{s['session_id']}", headers=nurse).json()["status"] == "active"

    at(T0 + TTL)
    got = client.get(f"{SESSIONS}/{s['session_id']}", headers=nurse).json()
    assert got["status"] == "expired" and got["token"] is None
    [row] = db_rows("SELECT status, ended_at FROM voice_sessions")
    assert row == {"status": "expired", "ended_at": T0 + TTL}
    assert voice_events(db_rows) == [s["session_id"]] * 2
    assert usage_rows(db_rows)[-1] == ("expired", None)
    assert [r["kind"] for r in outbox(db_rows)] == ["dispatch", "delete_room"]

    # Reading again changes nothing.
    listed = client.get(SESSIONS, params={"patient_id": PATIENT}, headers=nurse).json()
    assert listed[0]["status"] == "expired" and listed[0]["token"] is None
    assert len(voice_events(db_rows)) == 2


def test_list_releases_event_lock_before_closing_another_session(client, nurse, at, worker, monkeypatch):
    first = ready(client, nurse, worker)
    assert move(client, worker, first, "extracting")[0] == 200
    at(T0 + timedelta(seconds=1))
    second = start(client, nurse)["session_id"]
    at(T0 + TTL + timedelta(seconds=2))
    real_lock = voice_lifecycle.lock
    seen = []

    async def check_order(session, session_id):
        if session_id == first:
            # Represent a sweeper that already owns the other row and now needs the event lock.
            async with client.app.state.sessionmaker() as competitor, competitor.begin():
                await real_lock(competitor, first)
                assert await competitor.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"),
                                               {"key": events._ORDER_LOCK})
        seen.append(session_id)
        return await real_lock(session, session_id)

    monkeypatch.setattr(voice_lifecycle, "lock", check_order)
    result = client.get(SESSIONS, params={"patient_id": PATIENT}, headers=nurse)
    assert result.status_code == 200
    assert seen == [second, first]
    assert [row["status"] for row in result.json()] == ["expired", "failed"]


def test_create_expires_the_old_session_first(client, nurse, at, db_rows):
    old = start(client, nurse)["session_id"]
    at(T0 + timedelta(hours=1))
    new = start(client, nurse)
    assert new["status"] == "active" and datetime.fromisoformat(new["expires_at"]) == T0 + timedelta(hours=1) + TTL
    statuses = {r["session_id"]: r["status"] for r in db_rows("SELECT session_id, status FROM voice_sessions")}
    assert statuses == {old: "expired", new["session_id"]: "active"}
    assert voice_events(db_rows) == [old, old, new["session_id"]]


def test_create_is_not_blocked_when_another_request_expired_the_old_session_first(client, nurse, at, monkeypatch):
    """Create reads the old session as active; before it locks the row, another request expires it."""
    old = start(client, nurse)["session_id"]
    at(T0 + timedelta(hours=1))
    real_active = voice_api._active

    async def active_then_expired_elsewhere(session, patient_id):
        row = await real_active(session, patient_id)
        async with client.app.state.sessionmaker() as other:
            stale = await other.get(models.VoiceSessionRow, old)
            stale.status, stale.ended_at = "expired", T0 + timedelta(hours=1)
            await other.commit()
        return row

    monkeypatch.setattr(voice_api, "_active", active_then_expired_elsewhere)
    assert start(client, nurse)["status"] == "active"


def test_worker_cannot_move_an_expired_session(client, nurse, at, worker, db_rows):
    s = start(client, nurse)["session_id"]
    claim(client, worker, s)
    at(T0 + TTL + timedelta(minutes=1))
    code, body = move(client, worker, s, "extracting")
    assert code == 409 and body["code"] == "bad_transition"
    assert db_rows("SELECT status FROM voice_sessions") == [{"status": "expired"}]  # the expiry is kept
    assert len(voice_events(db_rows)) == 2


def test_sweep_expires_active_sessions_without_a_read(client, nurse, at, db_rows):
    s = start(client, nurse)["session_id"]
    loop = Loop(client, None)
    assert loop.tick(T0 + TTL - timedelta(seconds=1)).swept == []
    assert loop.tick(T0 + TTL).swept == [s]
    [row] = db_rows("SELECT status, ended_at FROM voice_sessions")
    assert row == {"status": "expired", "ended_at": T0 + TTL}
    assert voice_events(db_rows) == [s, s]
    assert loop.tick(T0 + TTL + timedelta(minutes=1)).swept == []


# ---------------------------------------------------------------- extracting deadline


def test_extracting_sets_a_deadline_and_the_sweep_fails_it(client, nurse, at, worker, db_rows):
    s = start(client, nurse)["session_id"]
    claim(client, worker, s)
    at(T0 + timedelta(minutes=4))
    assert move(client, worker, s, "extracting")[0] == 200
    deadline = T0 + timedelta(minutes=4) + EXTRACTING
    assert db_rows("SELECT extracting_deadline FROM voice_sessions") == [{"extracting_deadline": deadline}]
    assert client.get(f"{INTERNAL}/{s}", headers=worker).json()["extracting_deadline"] == deadline.isoformat(
    ).replace("+00:00", "Z")

    loop = Loop(client, None)
    assert loop.tick(deadline - timedelta(seconds=1)).swept == []
    assert loop.tick(deadline + TTL).swept == [s]  # after expires_at too: extracting never expires, it times out
    [row] = db_rows("SELECT status, error, ended_at FROM voice_sessions")
    assert row == {"status": "failed", "error": "extracting_timeout", "ended_at": deadline + TTL}
    assert voice_events(db_rows) == [s] * 3
    [entry] = db_rows("SELECT actor_id FROM audit_log WHERE action = 'voice_session_failed'")
    assert entry["actor_id"] is None
    assert [(r["kind"], r["status"]) for r in outbox(db_rows)] == [("dispatch", "skipped"),
                                                                    ("delete_room", "skipped")]
    at(deadline + TTL)
    assert finalize(client, worker, s, intake(s))[1]["code"] == "bad_transition"  # too late to finalize


def test_extracting_is_not_expired_before_its_deadline(client, nurse, at, worker, db_rows):
    s = start(client, nurse)["session_id"]
    claim(client, worker, s)
    at(T0 + TTL - timedelta(minutes=1))
    move(client, worker, s, "extracting")  # deadline: one minute after expires_at
    loop = Loop(client, None)
    assert loop.tick(T0 + TTL + timedelta(seconds=30)).swept == []
    at(T0 + TTL + timedelta(seconds=30))
    assert client.get(f"{INTERNAL}/{s}", headers=worker).json()["status"] == "extracting"
    assert finalize(client, worker, s, intake(s))[0] == 200


def test_overdue_extracting_fails_on_the_next_request(client, nurse, at, worker, db_rows):
    s = ready(client, nurse, worker)
    at(T0 + EXTRACTING)
    code, body = finalize(client, worker, s, intake(s))
    assert (code, body["code"]) == (409, "bad_transition")
    assert db_rows("SELECT status, error FROM voice_sessions") == [{"status": "failed", "error": "extracting_timeout"}]
    assert db_rows("SELECT 1 FROM data_items WHERE item_id = $1", f"{s}-intake") == []
    assert client.get(f"{SESSIONS}/{s}", headers=nurse).json()["error"] == "extracting_timeout"


# ---------------------------------------------------------------- the worker's lifecycle


def test_finalize_that_waits_on_the_lock_past_the_deadline_is_refused(client, nurse, at, worker, settings, db_rows):
    """The deadline is checked with the time the locks were taken, not the time the request arrived."""
    s = ready(client, nurse, worker)  # extracting, deadline T0 + EXTRACTING
    at(T0 + EXTRACTING - timedelta(seconds=1))  # the request arrives before the deadline
    locked, release = threading.Event(), threading.Event()

    async def hold_patient_lock() -> None:
        conn = await asyncpg.connect(**_connect_args(settings.database_url))
        try:
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"medx-patient:{PATIENT}")
                locked.set()
                await asyncio.to_thread(release.wait, 30)
        finally:
            await conn.close()

    holder = threading.Thread(target=asyncio.run, args=(hold_patient_lock(),))
    holder.start()
    assert locked.wait(10)
    answer: dict = {}
    request = threading.Thread(target=lambda: answer.update(r=finalize(client, worker, s, intake(s))))
    request.start()
    try:
        for _ in range(100):  # until finalize waits on the patient's lock
            if db_rows("SELECT 1 FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND query LIKE '%advisory%'"):
                break
            time.sleep(0.05)
        else:
            pytest.fail("finalize never waited on the patient's lock")
        at(T0 + EXTRACTING + timedelta(seconds=1))  # the deadline passes while it waits
    finally:
        release.set()
        holder.join(10)
        request.join(10)
    code, body = answer["r"]
    assert (code, body["code"]) == (409, "bad_transition")
    assert db_rows("SELECT status, error FROM voice_sessions") == [{"status": "failed", "error": "extracting_timeout"}]
    assert db_rows("SELECT 1 FROM data_items WHERE item_id = $1", f"{s}-intake") == []


def test_finalize_saves_the_item_and_completes_in_one_go(client, nurse, at, worker, db_rows):
    s = ready(client, nurse, worker)
    at(T0 + timedelta(minutes=1))
    usage = {"audio_seconds": 180.5, "asr_seconds": 12.0, "llm_tokens_in": 900, "llm_tokens_out": 300,
             "tts_characters": 1200, "asr_model": "typhoon-asr", "llm_model": "qwen3.5-9b", "tts_model": "tts-th"}
    code, body = finalize(client, worker, s, intake(s), usage=usage)
    assert code == 200, body
    [job] = db_rows("SELECT graph_id, stage FROM compile_jobs WHERE trigger_item_id = $1", f"{s}-intake")
    assert body == {"session_id": s, "status": "completed", "item_id": f"{s}-intake",
                    "result_item_id": f"{s}-intake", "graph_id": job["graph_id"]}
    assert job["stage"] == "t1"
    got = client.get(f"{SESSIONS}/{s}", headers=nurse).json()
    VoiceSession.model_validate(got)
    assert got["status"] == "completed" and got["result_item_id"] == f"{s}-intake" and got["token"] is None

    [row] = db_rows("SELECT status, result_item_id, ended_at FROM voice_sessions")
    assert row == {"status": "completed", "result_item_id": f"{s}-intake", "ended_at": T0 + timedelta(minutes=1)}
    saved = next(i for i in client.get(f"/patients/{PATIENT}/timeline", headers=nurse).json()
                 if i["item_id"] == f"{s}-intake")
    assert recent(saved["available_at"]) and saved["data_policy"] == "local_only"
    assert (saved["source"]["kind"], saved["source"]["record_id"]) == ("voice_agent", s)
    [item] = db_rows("SELECT author_id, author_service_id FROM data_items WHERE item_id = $1", f"{s}-intake")
    [svc] = db_rows("SELECT service_id FROM service_accounts WHERE name = 'voice-test'")
    assert item == {"author_id": None, "author_service_id": svc["service_id"]}

    assert voice_events(db_rows) == [s] * 3
    assert db_rows("SELECT item_id FROM events WHERE type = 'item_added'") == [{"item_id": f"{s}-intake"}]
    assert [r[0] for r in usage_rows(db_rows)] == ["minted", "extracting", "completed"]
    [done] = db_rows("SELECT llm_model, audio_seconds, actor FROM voice_usage WHERE event = 'completed'")
    assert done == {"llm_model": "qwen3.5-9b", "audio_seconds": 180.5, "actor": "voice-test"}
    actions = [r["action"] for r in db_rows("SELECT action FROM audit_log WHERE target_id = $1 ORDER BY id", s)]
    assert actions == ["voice_session_created", "voice_session_claimed", "voice_session_extracting",
                       "voice_session_completed"]
    [entry] = db_rows("SELECT detail FROM audit_log WHERE action = 'voice_session_completed'")
    assert '"actor_kind": "service"' in entry["detail"]
    assert [r["kind"] for r in outbox(db_rows)] == ["dispatch", "delete_room"]


def test_finalize_replay_returns_the_committed_result(client, nurse, at, worker, db_rows):
    s = ready(client, nurse, worker)
    first = finalize(client, worker, s, intake(s))
    counts = [len(db_rows(f"SELECT 1 FROM {t}")) for t in ("data_items", "compile_jobs", "events", "voice_usage",
                                                           "audit_log", "voice_outbox")]
    # The worker rebuilt the body after a lost response: new client time stamps, same content.
    rebuilt = intake(s, available_at="2026-11-17T09:09:00+00:00", event_time="2026-11-17T09:08:00+00:00")
    assert finalize(client, worker, s, rebuilt) == first
    assert finalize(client, worker, s, intake(s)) == first
    assert [len(db_rows(f"SELECT 1 FROM {t}")) for t in ("data_items", "compile_jobs", "events", "voice_usage",
                                                         "audit_log", "voice_outbox")] == counts

    code, body = finalize(client, worker, s, intake(s, text="Something else."))
    assert (code, body["code"]) == (409, "bad_transition")
    code, body = finalize(client, worker, s, intake(s, f"{s}-other"))
    assert (code, body["code"]) == (409, "bad_transition")


def test_finalize_is_atomic(client, nurse, at, worker, db_rows, monkeypatch):
    s = ready(client, nurse, worker)

    async def broken(*args, **kwargs):
        raise RuntimeError("the session update failed")

    monkeypatch.setattr(events, "voice_session_updated", broken)  # after the item, job and item event are added
    try:
        assert client.post(f"{INTERNAL}/{s}/finalize", json={"generation": 1, "item": intake(s)},
                           headers=worker).status_code == 500
    except RuntimeError:
        pass
    assert db_rows("SELECT 1 FROM data_items WHERE item_id = $1", f"{s}-intake") == []
    assert db_rows("SELECT 1 FROM compile_jobs") == []
    assert db_rows("SELECT 1 FROM events WHERE type = 'item_added'") == []
    assert db_rows("SELECT status, result_item_id FROM voice_sessions") == [
        {"status": "extracting", "result_item_id": None}]
    monkeypatch.undo()
    assert finalize(client, worker, s, intake(s))[0] == 200  # the retry goes through


def test_finalize_checks_the_item(client, nurse, at, worker, db_rows):
    s = ready(client, nurse, worker)
    other = other_patient(client, nurse)
    cases = [
        (intake(s, patient_id=other), 422, "wrong_patient"),
        (intake(s, source={"kind": "voice_agent", "record_id": "vs-other"}), 422, "wrong_session"),
        (intake(s, source={"kind": "voice_agent"}), 422, "wrong_session"),
        (intake(s, encounter_id="e-another-visit"), 422, "wrong_encounter"),
        ({k: v for k, v in intake(s).items() if k not in ("kind", "text")} | {"data_type": "Vitals", "heart_rate": 80},
         403, "forbidden"),  # the Voice Agent saves text only
        (intake(s, source={"kind": "synthetic", "record_id": s}), 403, "forbidden"),
        (intake(s, event_time="2099-01-01T00:00:00+00:00", available_at="2099-01-01T00:00:00+00:00"), 422,
         "validation_error"),  # event_time after the server's available_at
    ]
    for item, status, problem in cases:
        code, body = finalize(client, worker, s, item)
        assert (code, body.get("code")) == (status, problem), body
    assert client.post(f"{INTERNAL}/{s}/finalize", json={"generation": 1}, headers=worker).status_code == 422
    assert db_rows("SELECT 1 FROM data_items WHERE item_id LIKE 'vs-%'") == []
    assert db_rows("SELECT status FROM voice_sessions WHERE session_id = $1", s) == [{"status": "extracting"}]

    used = intake(s, "it-vitals")  # an id the seed already uses
    assert finalize(client, worker, s, used)[1]["code"] == "id_conflict"


def test_finalize_needs_the_items_scope(client, nurse, at, settings, capsys):
    code, out, err = cli(capsys, settings, "create-service", "--name", "voice-sessions-only", "--kind", "voice_agent",
                         "--scope", "voice_sessions:write")
    assert code == 0, err
    only = {"Authorization": f"Bearer {out.strip()}"}
    s = ready(client, nurse, only)
    code, body = finalize(client, only, s, intake(s))
    assert (code, body["code"]) == (403, "forbidden")


def test_no_saved_item_on_a_failed_session(client, nurse, at, worker, db_rows):
    s = ready(client, nurse, worker)
    assert fail(client, worker, s, "extraction_crashed")[0] == 200
    code, body = finalize(client, worker, s, intake(s))
    assert (code, body["code"]) == (409, "bad_transition")
    code, body = move(client, worker, s, "completed", result_item_id=f"{s}-intake")
    assert code == 422  # completing goes through finalize only
    r = client.post(f"/patients/{PATIENT}/items", json=intake(s), headers=worker)
    assert (r.status_code, r.json()["code"]) == (422, "use_voice_finalize")
    assert db_rows("SELECT 1 FROM data_items WHERE item_id LIKE 'vs-%'") == []
    assert db_rows("SELECT status, error FROM voice_sessions") == [{"status": "failed", "error": "extraction_crashed"}]


def test_finalize_from_active_is_allowed(client, nurse, at, worker, db_rows):
    s = start(client, nurse)["session_id"]
    claim(client, worker, s)
    code, body = finalize(client, worker, s, intake(s))  # the worker may skip extracting
    assert code == 200 and body["status"] == "completed"
    assert [r[0] for r in usage_rows(db_rows)] == ["minted", "completed"]


def test_finalize_needs_a_live_session(client, nurse, at, worker):
    s = start(client, nurse)["session_id"]
    claim(client, worker, s)
    at(T0 + TTL)
    code, body = finalize(client, worker, s, intake(s))  # expired first, then refused
    assert (code, body["code"]) == (409, "bad_transition")


def test_failed_through_status_with_a_code(client, nurse, at, worker, db_rows):
    """The worker reports failures through /status, with `error` or `code`."""
    s = start(client, nurse)["session_id"]
    claim(client, worker, s)
    code, body = move(client, worker, s, "failed", code="no_patient_speech")
    assert code == 200 and body["error"] == "no_patient_speech"
    assert move(client, worker, s, "failed", error="no_patient_speech")[0] == 200  # a repeat
    assert move(client, worker, s, "failed", code="Bad Code")[0] == 422
    assert move(client, worker, s, "failed", code="x", error="x")[0] == 422


@pytest.mark.parametrize("from_extracting", [False, True])
def test_fail_from_active_or_extracting(client, nurse, at, worker, from_extracting, db_rows):
    s = start(client, nurse)["session_id"]
    claim(client, worker, s)
    if from_extracting:
        assert move(client, worker, s, "extracting")[0] == 200
    code, body = fail(client, worker, s, "asr_timeout", usage={"audio_seconds": 3})
    assert code == 200 and body["status"] == "failed" and body["error"] == "asr_timeout"
    assert [r["kind"] for r in outbox(db_rows)] == ["dispatch", "delete_room"]
    # A new session can start once the old one is no longer active.
    start(client, nurse)


def test_illegal_transitions_are_409(client, nurse, at, worker, db_rows):
    s = ready(client, nurse, worker)
    assert finalize(client, worker, s, intake(s))[0] == 200
    for status, extra in (("extracting", {}), ("failed", {"error": "late"})):
        code, body = move(client, worker, s, status, **extra)
        assert (code, body["code"]) == (409, "bad_transition")
    assert fail(client, worker, s)[1]["code"] == "bad_transition"

    f = start(client, nurse)["session_id"]
    claim(client, worker, f)
    fail(client, worker, f, "boom")
    assert move(client, worker, f, "extracting")[0] == 409
    assert finalize(client, worker, f, intake(f))[0] == 409
    assert db_rows("SELECT status FROM voice_sessions WHERE session_id = $1", f) == [{"status": "failed"}]


def test_repeats_are_idempotent(client, nurse, at, worker, db_rows):
    s = start(client, nurse)["session_id"]
    claim(client, worker, s)
    assert move(client, worker, s, "extracting")[0] == 200
    counts = (len(voice_events(db_rows)), len(usage_rows(db_rows)))
    assert move(client, worker, s, "extracting")[0] == 200
    assert (len(voice_events(db_rows)), len(usage_rows(db_rows))) == counts

    f = start(client, nurse)["session_id"]
    claim(client, worker, f)
    assert fail(client, worker, f, "boom")[0] == 200
    assert fail(client, worker, f, "boom")[0] == 200
    assert move(client, worker, f, "failed", error="boom")[0] == 200
    assert fail(client, worker, f, "other")[0] == 409
    assert voice_events(db_rows).count(f) == 2


@pytest.mark.parametrize(
    "body",
    [
        {"status": "extracting"},  # no generation
        {"status": "extracting", "generation": 0},
        {"status": "completed", "generation": 1, "result_item_id": "it-intake"},
        {"status": "failed", "generation": 1},
        {"status": "failed", "generation": 1, "error": ""},
        {"status": "failed", "generation": 1, "error": "   "},  # would be stored, then fail the contract on every read
        {"status": "extracting", "generation": 1, "error": "no"},
        {"status": "active", "generation": 1},
        {"status": "expired", "generation": 1},
        {"status": "extracting", "generation": 1, "usage": {"audio_seconds": -1}},
        {"status": "extracting", "generation": 1, "usage": {"llm_tokens_in": -5}},
        {"status": "extracting", "generation": 1, "usage": {"surprise": 1}},
    ],
)
def test_bad_status_body_is_422(client, nurse, at, worker, body):
    s = start(client, nurse)["session_id"]
    assert client.post(f"{INTERNAL}/{s}/status", json=body, headers=worker).status_code == 422


@pytest.mark.parametrize("body", [{"generation": 1}, {"generation": 1, "code": "Not A Code"},
                                  {"generation": 1, "code": "x" * 65}, {"code": "boom"}])
def test_bad_fail_body_is_422(client, nurse, at, worker, body):
    s = start(client, nurse)["session_id"]
    assert client.post(f"{INTERNAL}/{s}/fail", json=body, headers=worker).status_code == 422


def test_unknown_session_is_404_for_the_worker(client, worker):
    assert move(client, worker, "vs-nope", "extracting")[0] == 404
    assert claim(client, worker, "vs-nope")[0] == 404
    assert fail(client, worker, "vs-nope")[0] == 404
    assert finalize(client, worker, "vs-nope", intake("vs-nope"))[0] == 404


def test_worker_routes_need_the_voice_sessions_scope(client, nurse, at, settings, capsys):
    s = start(client, nurse)["session_id"]
    calls = [("POST", f"{INTERNAL}/{s}/status", {"status": "extracting", "generation": 1}),
             ("POST", f"{INTERNAL}/{s}/claim", {"worker_id": "w"}),
             ("POST", f"{INTERNAL}/{s}/fail", {"generation": 1, "code": "boom"}),
             ("POST", f"{INTERNAL}/{s}/finalize", {"generation": 1, "item": intake(s)}),
             ("GET", f"{INTERNAL}/{s}", None)]
    for method, url, body in calls:
        r = client.request(method, url, json=body, headers=login(client, "admin-demo"))
        assert r.status_code == 403 and r.json()["code"] == "service_only"
    for name, kind, scope in (("graph-x", "case_graph", []), ("voice-items", "voice_agent", ["--scope", "items:voice"])):
        code, out, err = cli(capsys, settings, "create-service", "--name", name, "--kind", kind, *scope)
        assert code == 0, err
        for method, url, body in calls:
            r = client.request(method, url, json=body, headers={"Authorization": f"Bearer {out.strip()}"})
            assert r.status_code == 403 and r.json()["code"] == "forbidden"


# ---------------------------------------------------------------- the outbox: dispatch and delete_room


def test_creation_writes_the_dispatch_row_in_the_same_transaction(client, nurse, at, db_rows, monkeypatch):
    s = start(client, nurse)["session_id"]
    [row] = outbox(db_rows)
    assert {k: row[k] for k in ("kind", "session_id", "room", "status", "attempts")} == {
        "kind": "dispatch", "session_id": s, "room": f"medx-voice-{s}", "status": "pending", "attempts": 0}
    assert row["request_id"].startswith("vo-")

    async def broken(*args, **kwargs):
        raise RuntimeError("the event insert failed")

    other = other_patient(client, nurse)
    monkeypatch.setattr(events, "voice_session_updated", broken)  # after the session and its outbox row are added
    try:
        assert client.post(SESSIONS, json={"patient_id": other}, headers=nurse).status_code == 500
    except RuntimeError:
        pass
    assert db_rows("SELECT 1 FROM voice_sessions WHERE patient_id = $1", other) == []
    assert len(outbox(db_rows)) == 1


def test_dispatch_is_sent_once(client, nurse, at, db_rows):
    s = start(client, nurse)["session_id"]
    lk = FakeLiveKit()
    loop = Loop(client, lk)
    result = loop.tick()
    [row] = outbox(db_rows)
    assert result.outbox == {1: "sent"} and row["status"] == "sent" and row["dispatch_id"] == "AD_1"
    [(made, room_body, room_headers), (method, body, headers)] = lk.calls
    assert made == "CreateRoom"  # the room first: livekit-server's auto-create is off
    assert room_body["name"] == f"medx-voice-{s}" and room_body["empty_timeout"] == int(TTL.total_seconds())
    assert room_body["departure_timeout"] > TTL.total_seconds() + EXTRACTING.total_seconds()
    assert grants(room_headers) == {"roomCreate": True}
    assert method == "CreateDispatch"
    assert body == {"room": f"medx-voice-{s}", "agent_name": "medx-intake", "metadata": json.dumps({"session_id": s})}
    assert json.loads(body["metadata"]) == {"session_id": s}  # nothing else: no policy, no patient
    assert headers["x-request-id"] == row["request_id"]
    assert grants(headers) == {"roomAdmin": True, "room": f"medx-voice-{s}"}
    assert loop.tick(T0 + timedelta(minutes=1)).outbox == {}
    assert len(lk.calls) == 2


def test_lost_answer_is_reconciled_before_a_retry(client, nurse, at, db_rows):
    s = start(client, nurse)["session_id"]
    lk = FakeLiveKit()
    lk.script["CreateDispatch"] = ["timeout_after"]  # LiveKit made the dispatch, but the answer was lost
    loop = Loop(client, lk)
    assert loop.tick().outbox == {1: "pending"}
    [row] = outbox(db_rows)
    assert (row["attempts"], row["error"]) == (1, "ReadTimeout")
    assert loop.tick(loop.now + timedelta(seconds=4)).outbox == {}  # still backing off (5 s)
    assert loop.tick(loop.now + timedelta(seconds=2)).outbox == {1: "sent"}
    assert lk.methods() == ["CreateRoom", "CreateDispatch", "ListDispatch"]  # found it; not sent twice
    assert len(lk.dispatches) == 1
    assert outbox(db_rows)[0]["dispatch_id"] == "AD_1"
    assert lk.calls[2][1] == {"room": f"medx-voice-{s}"}


@pytest.mark.parametrize("first", ["connect_error", 503])
def test_retry_after_a_send_that_never_made_the_room(client, nurse, at, db_rows, first):
    """The first try failed before LiveKit made the room, so ListDispatch answers not_found: that means no
    dispatch, and the retry sends."""
    s = start(client, nurse)["session_id"]
    lk = FakeLiveKit()
    lk.script["CreateRoom"] = [first]
    loop = Loop(client, lk)
    assert loop.tick().outbox == {1: "pending"}
    assert loop.tick(loop.now + timedelta(seconds=6)).outbox == {1: "sent"}
    assert lk.methods() == ["CreateRoom", "ListDispatch", "CreateRoom", "CreateDispatch"]
    assert lk.calls[1][1] == {"room": f"medx-voice-{s}"}
    assert len(lk.dispatches) == 1 and outbox(db_rows)[0]["dispatch_id"] == "AD_1"


@pytest.mark.parametrize("answer", [(503, "unavailable"), (408, "deadline_exceeded"), (504, "deadline_exceeded"),
                                    (504, None), "timeout"])
def test_list_dispatch_timeout_on_a_room_that_was_never_made_is_confirmed_with_list_rooms(client, nurse, at, db_rows,
                                                                                           answer):
    """ListDispatch for a room that was never made may time out instead of answering not_found. ListRooms
    confirms the room isn't there, so the retry sends."""
    s = start(client, nurse)["session_id"]
    lk = FakeLiveKit()
    lk.script["CreateRoom"] = ["connect_error"]
    if answer == "timeout":  # no answer at all: a timeout on our side
        real = lk.handler

        def handler(request):
            if request.url.path.endswith("/ListDispatch"):
                lk.calls.append(("ListDispatch", json.loads(request.content), dict(request.headers)))
                raise httpx.ReadTimeout("no answer", request=request)
            return real(request)

        lk.handler = handler
    else:
        lk.script["ListDispatch"] = [answer]
    loop = Loop(client, lk)
    assert loop.tick().outbox == {1: "pending"}
    assert loop.tick(loop.now + timedelta(seconds=6)).outbox == {1: "sent"}
    assert lk.methods() == ["CreateRoom", "ListDispatch", "ListRooms", "CreateRoom", "CreateDispatch"]
    _, body, headers = lk.calls[2]
    assert body == {"names": [f"medx-voice-{s}"]} and grants(headers) == {"roomList": True}
    assert len(lk.dispatches) == 1


@pytest.mark.parametrize("answer", [(503, "unavailable"), (504, "deadline_exceeded")])
def test_list_dispatch_timeout_on_a_room_that_exists_backs_off(client, nurse, at, db_rows, answer):
    """The room exists, so an earlier dispatch may be in it: don't send blind, try again later."""
    start(client, nurse)
    lk = FakeLiveKit()
    lk.script["CreateDispatch"] = ["timeout_after"]
    lk.script["ListDispatch"] = [answer]
    loop = Loop(client, lk)
    loop.tick()
    assert loop.tick(loop.now + timedelta(seconds=6)).outbox == {1: "pending"}
    assert lk.methods() == ["CreateRoom", "CreateDispatch", "ListDispatch", "ListRooms"]
    assert loop.tick(loop.now + timedelta(seconds=11)).outbox == {1: "sent"}
    assert lk.methods()[4:] == ["ListDispatch"] and len(lk.dispatches) == 1


@pytest.mark.parametrize("answer", [(404, "bad_route"), (404, None), 404, (500, "internal")])
def test_other_list_dispatch_failures_still_back_off(client, nurse, at, db_rows, answer):
    """Only Twirp `not_found` means "no room": a bare 404 (or Twirp's bad_route, a wrong URL) is an error."""
    start(client, nurse)
    lk = FakeLiveKit()
    lk.script["CreateRoom"] = ["connect_error"]
    lk.script["ListDispatch"] = [answer]
    loop = Loop(client, lk)
    loop.tick()
    assert loop.tick(loop.now + timedelta(seconds=6)).outbox == {1: "pending"}
    assert lk.methods() == ["CreateRoom", "ListDispatch"]
    assert loop.tick(loop.now + timedelta(seconds=11)).outbox == {1: "sent"}
    assert lk.methods() == ["CreateRoom", "ListDispatch", "ListDispatch", "CreateRoom", "CreateDispatch"]
    assert len(lk.dispatches) == 1


def test_list_dispatch_errors_are_classified():
    assert LiveKitError("http 404", ambiguous=False, status=404, twirp_code="not_found").not_found
    assert not LiveKitError("http 404", ambiguous=False, status=404, twirp_code="bad_route").not_found
    assert not LiveKitError("http 404", ambiguous=False, status=404).not_found
    assert LiveKitError("http 503", ambiguous=True, status=503, twirp_code="unavailable").unsure
    assert LiveKitError("http 408", ambiguous=False, status=408, twirp_code="deadline_exceeded").unsure
    assert LiveKitError("ReadTimeout", ambiguous=True).unsure
    assert not LiveKitError("http 503", ambiguous=True, status=503, twirp_code="internal").unsure
    assert not LiveKitError("ConnectError", ambiguous=False).unsure


def test_retries_reuse_the_request_id(client, nurse, at, db_rows):
    start(client, nurse)
    lk = FakeLiveKit()
    lk.script["CreateDispatch"] = ["connect_error", 503]
    loop = Loop(client, lk)
    for step in (0, 6, 11):
        loop.tick(loop.now + timedelta(seconds=step))
    [row] = outbox(db_rows)
    assert row["status"] == "sent" and row["attempts"] == 3
    assert lk.methods() == ["CreateRoom", "CreateDispatch", "ListDispatch", "CreateRoom", "CreateDispatch",
                            "ListDispatch", "CreateRoom", "CreateDispatch"]
    assert {h["x-request-id"] for m, _, h in lk.calls if m == "CreateRoom"} == {row["request_id"]}
    ids = {h["x-request-id"] for m, _, h in lk.calls if m == "CreateDispatch"}
    assert ids == {row["request_id"]}
    assert len(lk.dispatches) == 1


def test_failures_back_off_then_give_up(client, nurse, at, db_rows, monkeypatch):
    monkeypatch.setattr(voice_runtime, "MAX_ATTEMPTS", 2)
    start(client, nurse)
    lk = FakeLiveKit()
    lk.script["CreateDispatch"] = [503, 503]
    loop = Loop(client, lk)
    assert loop.tick().outbox == {1: "pending"}
    assert loop.tick(loop.now + timedelta(seconds=6)).outbox == {1: "failed", 2: "sent"}
    row = outbox(db_rows)[0]
    assert (row["status"], row["attempts"], row["error"]) == ("failed", 2, "http 503")
    assert db_rows("SELECT status, error FROM voice_sessions") == [
        {"status": "failed", "error": "livekit_dispatch_failed"}]


@pytest.mark.parametrize("status", [401, 403])
def test_dispatch_credentials_fail_immediately_and_release_patient(client, nurse, at, status):
    s = start(client, nurse)
    lk = FakeLiveKit()
    lk.script["CreateRoom"] = [status]
    assert Loop(client, lk).tick().outbox == {1: "failed", 2: "sent"}
    ended = client.get(f"{SESSIONS}/{s['session_id']}", headers=nurse).json()
    assert ended["status"] == "failed" and ended["token"] is None
    assert start(client, nurse)["session_id"] != s["session_id"]


@pytest.mark.parametrize("late_claim", [False, True])
def test_unclaimed_sent_dispatch_fails_and_releases_slot(client, nurse, worker, at, late_claim):
    first = start(client, nurse)["session_id"]
    loop = Loop(client, FakeLiveKit())
    assert loop.tick().outbox == {1: "sent"}
    deadline = loop.now + voice_lifecycle.CLAIM_TIMEOUT
    assert loop.tick(deadline - timedelta(microseconds=1)).swept == []
    at(deadline)
    if late_claim:
        assert claim(client, worker, first)[0] == 409
    result = loop.tick(deadline)
    assert result.outbox == {2: "sent"}
    assert result.swept == ([] if late_claim else [first])
    ended = client.get(f"{SESSIONS}/{first}", headers=nurse).json()
    assert ended["status"] == "failed" and ended["error"] == "voice_worker_unavailable" and ended["token"] is None
    assert start(client, nurse)["session_id"] != first


def test_loop_recovers_old_terminal_dispatch(client, nurse, at, raw_db):
    first = start(client, nurse)
    raw_db("UPDATE voice_outbox SET status='failed', error='http 401' WHERE kind='dispatch'")
    assert Loop(client, FakeLiveKit()).tick().swept == [first["session_id"]]
    assert start(client, nurse)["session_id"] != first["session_id"]


def test_skipped_without_livekit(client, nurse, at, worker, db_rows):
    s = ready(client, nurse, worker)
    fail(client, worker, s)
    assert Loop(client, None).tick().outbox == {1: "skipped", 2: "skipped"}
    assert [(r["kind"], r["status"], r["error"]) for r in outbox(db_rows)] == [
        ("dispatch", "skipped", "livekit_not_configured"), ("delete_room", "skipped", "livekit_not_configured")]


def test_dispatch_is_skipped_once_the_session_is_over(client, nurse, at, worker, db_rows):
    s = ready(client, nurse, worker)
    fail(client, worker, s)
    lk = FakeLiveKit()
    Loop(client, lk).tick()
    assert [(r["kind"], r["status"], r["error"]) for r in outbox(db_rows)] == [
        ("dispatch", "skipped", "session_not_active"), ("delete_room", "sent", None)]
    assert lk.methods() == ["DeleteRoom"]


@pytest.mark.parametrize("end", ["completed", "failed", "expired", "extracting_timeout"])
def test_delete_room_is_queued_and_sent_when_a_session_ends(client, nurse, at, worker, db_rows, end):
    lk = FakeLiveKit()
    loop = Loop(client, lk)
    s = start(client, nurse)["session_id"]
    loop.tick()  # dispatched
    claim(client, worker, s)
    if end == "expired":
        loop.now = T0 + TTL
    else:
        move(client, worker, s, "extracting")
        if end == "completed":
            assert finalize(client, worker, s, intake(s))[0] == 200
        elif end == "failed":
            fail(client, worker, s)
        else:
            loop.now = T0 + EXTRACTING
    assert len(outbox(db_rows, s)) == (1 if end in ("expired", "extracting_timeout") else 2)
    loop.tick()
    rows = outbox(db_rows, s)
    assert [(r["kind"], r["status"]) for r in rows] == [("dispatch", "sent"), ("delete_room", "sent")]
    assert rows[0]["request_id"] != rows[1]["request_id"]
    assert lk.methods() == ["CreateRoom", "CreateDispatch", "DeleteRoom"]
    _, body, headers = lk.calls[2]
    assert body == {"room": f"medx-voice-{s}"} and headers["x-request-id"] == rows[1]["request_id"]
    assert grants(headers) == {"roomCreate": True}


def test_delete_of_a_missing_room_counts_as_done(client, nurse, at, worker, db_rows):
    s = ready(client, nurse, worker)
    fail(client, worker, s)
    lk = FakeLiveKit()
    lk.script["DeleteRoom"] = [(404, "not_found")]
    Loop(client, lk).tick()
    assert outbox(db_rows)[1]["status"] == "sent"


def test_delete_room_bad_route_is_not_done(client, nurse, at, worker, db_rows):
    """A 404 that is Twirp's bad_route (a wrong URL) is an error, not a missing room."""
    s = ready(client, nurse, worker)
    fail(client, worker, s)
    lk = FakeLiveKit()
    lk.script["DeleteRoom"] = [(404, "bad_route")]
    Loop(client, lk).tick()
    assert (outbox(db_rows)[1]["status"], outbox(db_rows)[1]["error"]) == ("pending", "http 404")


@pytest.mark.parametrize("answer", [401, 403, (401, "unauthenticated")])
def test_delete_room_auth_error_keeps_retrying(client, nurse, at, worker, db_rows, answer):
    """Unlike a dispatch, room cleanup survives a credential problem: it retries once keys are fixed."""
    s = ready(client, nurse, worker)
    fail(client, worker, s)
    lk = FakeLiveKit()
    lk.script["DeleteRoom"] = [answer]
    loop = Loop(client, lk)
    loop.tick()
    assert outbox(db_rows)[1]["status"] == "pending"
    loop.tick(loop.now + timedelta(seconds=6))
    assert outbox(db_rows)[1]["status"] == "sent"


def test_outbox_queue_is_one_row_per_session_and_kind(client, nurse, at, db_rows):
    s = start(client, nurse)["session_id"]

    async def twice():
        async with client.app.state.sessionmaker() as session:
            row = await session.get(models.VoiceSessionRow, s)
            for _ in range(2):
                await voice_lifecycle.queue(session, row, voice_lifecycle.DELETE_ROOM, T0)
            await session.commit()

    client.portal.call(twice)
    assert [r["kind"] for r in outbox(db_rows)] == ["dispatch", "delete_room"]


@pytest.mark.parametrize("internal", [None, "http://livekit:7880"])
def test_server_api_calls_use_the_internal_url(internal):
    """Inside compose the browser's URL is the backend's own container: dispatch must go to LiveKit's name."""
    settings = Settings(livekit_url="ws://localhost:7880", livekit_api_key="key", livekit_api_secret=SECRET,
                        livekit_internal_url=internal)
    assert make_minter(settings).server_url == "ws://localhost:7880"  # what the browser gets, either way
    lk, fake = make_livekit(settings), FakeLiveKit()
    lk._client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))

    async def call() -> None:
        try:
            await lk.create_dispatch(room="medx-voice-vs-x", agent_name="medx-intake", metadata="{}", request_id="vo-1")
        finally:
            await lk.aclose()

    asyncio.run(call())
    [url] = fake.urls
    expected = internal or "http://localhost:7880"
    assert lk.base == expected and str(url) == f"{expected}/twirp/livekit.AgentDispatchService/CreateDispatch"


def test_internal_url_needs_the_other_livekit_settings():
    with pytest.raises(ValueError, match="MEDX_LIVEKIT_INTERNAL_URL"):
        Settings(livekit_internal_url="http://livekit:7880")


def test_livekit_url_becomes_http():
    assert http_url("wss://lk.example.test") == "https://lk.example.test"
    assert http_url("ws://localhost:7880") == "http://localhost:7880"
    assert http_url("https://lk.example.test") == "https://lk.example.test"


# ---------------------------------------------------------------- usage log


def test_usage_log_and_totals(client, nurse, at, worker):
    s = start(client, nurse)["session_id"]
    claim(client, worker, s)
    move(client, worker, s, "extracting", usage={"audio_seconds": 60, "asr_seconds": 4.5})
    at(T0 + timedelta(minutes=1))
    finalize(client, worker, s, intake(s),
             usage={"llm_tokens_in": 100, "llm_tokens_out": 40, "tts_characters": 500, "llm_model": "qwen3.5-9b"})
    other = other_patient(client, nurse)
    at(T0 + timedelta(minutes=3))
    o = start(client, nurse, other)["session_id"]
    claim(client, worker, o)
    fail(client, worker, o, "boom", usage={"audio_seconds": 5})

    admin = login(client, "admin-demo")
    log = client.get(USAGE, headers=admin).json()
    assert [r["event"] for r in log["rows"]] == ["failed", "minted", "completed", "extracting", "minted"]
    assert log["rows"][2]["llm_model"] == "qwen3.5-9b" and log["rows"][2]["actor"] == "voice-test"
    assert log["totals"] == {
        "rows": 5, "sessions": 2,
        "events": {"minted": 2, "extracting": 1, "completed": 1, "failed": 1, "expired": 0},
        "audio_seconds": 65.0, "asr_seconds": 4.5, "llm_tokens_in": 100, "llm_tokens_out": 40, "tts_characters": 500,
    }

    mine = client.get(USAGE, params={"patient_id": PATIENT}, headers=admin).json()
    assert mine["totals"]["sessions"] == 1 and mine["totals"]["audio_seconds"] == 60.0
    window = {"since": (T0 + timedelta(minutes=1)).isoformat(), "until": (T0 + timedelta(minutes=3)).isoformat()}
    assert [r["event"] for r in client.get(USAGE, params=window, headers=admin).json()["rows"]] == ["completed"]
    limited = client.get(USAGE, params={"limit": 1}, headers=admin).json()
    assert len(limited["rows"]) == 1 and limited["totals"]["rows"] == 5

    assert client.get(USAGE, params={"since": "2026-11-17T09:00:00"}, headers=admin).status_code == 422  # no zone
    assert client.get(USAGE, headers=nurse).json()["code"] == "forbidden"
    assert client.get(USAGE, headers=worker).json()["code"] == "staff_only"


@pytest.mark.parametrize("sql", ["UPDATE voice_usage SET actor = 'someone'", "DELETE FROM voice_usage"])
def test_voice_usage_is_append_only(client, nurse, at, raw_db, sql):
    start(client, nurse)
    with pytest.raises(asyncpg.RestrictViolationError, match="append-only"):
        raw_db(sql)


# ---------------------------------------------------------------- local_only egress: LiveKit on the allowlist


def test_local_only_allowed_needs_both_livekit_urls_on_the_allowlist():
    lk = {"livekit_api_key": "key", "livekit_api_secret": SECRET}
    assert local_only_allowed(Settings())  # no LiveKit: fake dev tokens, nothing leaves the backend
    ok = "ws://localhost:7880,http://livekit:7880"
    assert local_only_allowed(Settings(livekit_url="ws://localhost:7880", livekit_internal_url="http://livekit:7880",
                                       voice_local_only_allowlist=ok, **lk))
    assert local_only_allowed(Settings(livekit_url="ws://localhost:7880", voice_local_only_allowlist="ws://localhost:7880",
                                       **lk))  # no internal URL: the server API URL is the same one
    for url, internal, allow in [
        ("ws://localhost:7880", "http://livekit:7880", ""),                         # empty: fail closed
        ("ws://localhost:7880", "http://livekit:7880", "ws://localhost:7880"),      # the internal URL is missing
        ("wss://medx.livekit.cloud", "http://livekit:7880", "http://livekit:7880"),  # the browser's URL is hosted
        ("wss://medx.livekit.cloud", None, "ws://localhost:7880"),
    ]:
        assert not local_only_allowed(Settings(livekit_url=url, livekit_internal_url=internal,
                                               voice_local_only_allowlist=allow, **lk)), (url, internal, allow)
    assert make_minter(Settings(livekit_url="ws://localhost:7880", voice_local_only_allowlist="ws://localhost:7880",
                                **lk)).local_only_allowed
    assert not make_minter(Settings(livekit_url="wss://medx.livekit.cloud", **lk)).local_only_allowed
    assert DevMinter.local_only_allowed


def test_local_only_session_is_refused_with_a_livekit_off_the_allowlist(client, nurse, at, db_rows):
    client.app.state.token_minter = LiveKitMinter("wss://medx.livekit.cloud", "APIkey123", SECRET)
    r = client.post(SESSIONS, json={"patient_id": PATIENT}, headers=nurse)
    assert r.status_code == 409 and r.json()["code"] == "livekit_not_allowlisted"
    assert db_rows("SELECT 1 FROM voice_sessions") == [] and outbox(db_rows) == []
    assert usage_rows(db_rows) == []


def test_no_token_for_a_local_only_session_once_livekit_is_off_the_allowlist(client, nurse, at, db_rows):
    """A session made while LiveKit was allowed; then the configuration changed (e.g. a restart)."""
    s = start(client, nurse)["session_id"]
    client.app.state.token_minter = LiveKitMinter("wss://medx.livekit.cloud", "APIkey123", SECRET)
    for who in (nurse, login(client, "doctor-demo")):  # neither the speaker nor an observer
        r = client.get(f"{SESSIONS}/{s}", headers=who)
        assert r.status_code == 409 and r.json()["code"] == "livekit_not_allowlisted"
    assert usage_rows(db_rows) == [("minted", "nurse-demo")]  # only the first, allowed, mint


def test_external_allowed_session_may_use_any_livekit(client, nurse, at, worker, monkeypatch, db_rows):
    client.app.state.token_minter = LiveKitMinter("wss://medx.livekit.cloud", "APIkey123", SECRET)
    monkeypatch.setattr(voice_api, "session_policy", lambda patient, settings: voice_api.DataPolicy.EXTERNAL_ALLOWED)
    s = start(client, nurse)
    assert s["server_url"] == "wss://medx.livekit.cloud" and s["token"] is None
    assert claim(client, worker, s["session_id"])[0] == 200  # worker can arrive before dispatch acknowledgment
    loop = Loop(client, FakeLiveKit())
    loop.tick()
    assert voice_events(db_rows) == [s["session_id"]] * 2
    assert loop.tick(loop.now + voice_lifecycle.CLAIM_TIMEOUT).swept == []
    assert client.get(f"{SESSIONS}/{s['session_id']}", headers=nurse).json()["token"]


def test_local_only_dispatch_is_skipped_when_livekit_is_off_the_allowlist(client, nurse, at, db_rows):
    start(client, nurse)
    lk = FakeLiveKit()
    assert Loop(client, lk, local_only_allowed=False).tick().outbox == {1: "skipped", 2: "skipped"}
    assert lk.calls == [] and outbox(db_rows)[0]["error"] == "livekit_not_allowlisted"


# ---------------------------------------------------------------- encounter: the intake joins the visit's graph


def test_finalized_intake_and_vitals_of_one_encounter_land_in_one_t1_graph(client, nurse, at, worker, db_rows):
    """The worker sends the intake without an encounter; finalize stamps the session's, so the Compiler (exact
    encounter match) puts the transcript in the same T1 graph as the visit's vitals."""
    vitals = {"data_type": "Vitals", "item_id": "v-voice-enc", "patient_id": PATIENT, "encounter_id": ENCOUNTER,
              "available_at": "2026-11-17T09:00:00+00:00", "source": {"kind": "staff_entry"},
              "data_policy": "local_only", "heart_rate": 96, "spo2": 97}
    assert client.post(f"/patients/{PATIENT}/items", json=vitals, headers=nurse).status_code == 201
    s = ready(client, nurse, worker)
    assert client.get(f"{INTERNAL}/{s}", headers=worker).json()["encounter_id"] == ENCOUNTER
    item = intake(s)
    assert "encounter_id" not in item
    code, body = finalize(client, worker, s, item)
    assert code == 200, body
    [saved] = db_rows("SELECT encounter_id FROM data_items WHERE item_id = $1", f"{s}-intake")
    assert saved["encounter_id"] == ENCOUNTER
    assert finalize(client, worker, s, item)[0] == 200  # a replay of the same body still matches

    while client.portal.call(jobs.compile_next, client.app.state.sessionmaker, demo_profile()) is not None:
        pass
    graph = client.get(f"/graphs/{body['graph_id']}", headers=nurse).json()["graph"]
    assert graph["encounter_id"] == ENCOUNTER
    inputs = {n["node_id"]: n["input_item_ids"] for n in graph["nodes"]}
    assert f"{s}-intake" in inputs["read_text"] and "v-voice-enc" in inputs["read_vitals"]
