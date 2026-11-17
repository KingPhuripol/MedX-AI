"""Voice sessions (DESIGN.md C7, S1-R33) and the voice usage log (S2-R46). Needs Postgres."""

from datetime import UTC, datetime, timedelta

import asyncpg
import jwt
import pytest
from medx_contracts.api import VoiceSession
from medx_contracts.examples import PATIENT

from medx_backend import models
from medx_backend.api import voice as voice_api
from medx_backend.config import Settings
from medx_backend.voice_tokens import DEV_SERVER_URL, DevMinter, LiveKitMinter, make_minter

from .conftest import login
from .test_auth import cli, voice_text

SESSIONS = "/voice/sessions"
USAGE = "/internal/voice/usage"
T0 = datetime(2026, 11, 17, 9, 0, tzinfo=UTC)
TTL = timedelta(minutes=15)


def status_url(session_id: str) -> str:
    return f"/internal/voice/sessions/{session_id}/status"


@pytest.fixture
def at(client):
    """Set the time the voice endpoints see: `at(T0 + timedelta(minutes=5))`."""

    def set_time(when: datetime) -> None:
        client.app.dependency_overrides[voice_api.clock] = lambda: when

    set_time(T0)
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


def move(client, headers, session_id: str, status: str, **body) -> tuple[int, dict]:
    r = client.post(status_url(session_id), json={"status": status, **body}, headers=headers)
    return r.status_code, r.json()


def voice_events(db_rows) -> list[str]:
    return [r["session_id"] for r in db_rows("SELECT session_id FROM events WHERE type = 'voice_session_updated'")]


def usage_rows(db_rows) -> list[tuple[str, str | None]]:
    return [(r["event"], r["actor"]) for r in db_rows("SELECT event, actor FROM voice_usage ORDER BY id")]


def other_patient(client, nurse) -> str:
    return client.post("/patients", json={"display_name": "Synthetic C"}, headers=nurse).json()["patient_id"]


# ---------------------------------------------------------------- staff: create, list, get


def test_create_list_get(client, nurse, at, db_rows):
    s = start(client, nurse)
    VoiceSession.model_validate(s)
    assert s["status"] == "active" and s["patient_id"] == PATIENT and s["mode"] == "cascade"
    assert s["server_url"] == DEV_SERVER_URL and s["token"].startswith("dev-fake-token.")
    assert datetime.fromisoformat(s["expires_at"]) == T0 + TTL

    listed = client.get(SESSIONS, params={"patient_id": PATIENT}, headers=nurse).json()
    assert [x["session_id"] for x in listed] == [s["session_id"]] and listed[0]["token"]
    got = client.get(f"{SESSIONS}/{s['session_id']}", headers=login(client, "doctor-demo")).json()
    assert got["status"] == "active" and "doctor-demo" in got["token"]  # each reader gets their own identity

    [row] = db_rows("SELECT patient_id, mode, language, status, created_by, ended_at FROM voice_sessions")
    assert row == {"patient_id": PATIENT, "mode": "cascade", "language": "th", "status": "active",
                   "created_by": "nurse-demo", "ended_at": None}
    assert usage_rows(db_rows) == [("minted", "nurse-demo"), ("minted", "nurse-demo"), ("minted", "doctor-demo")]
    assert voice_events(db_rows) == [s["session_id"]]
    [entry] = db_rows("SELECT actor_id, target_id FROM audit_log WHERE action = 'voice_session_created'")
    assert entry == {"actor_id": "nurse-demo", "target_id": s["session_id"]}


def test_unknown_patient_or_session_is_404(client, nurse, at):
    assert client.post(SESSIONS, json={"patient_id": "p-nope"}, headers=nurse).status_code == 404
    assert client.get(SESSIONS, params={"patient_id": "p-nope"}, headers=nurse).status_code == 404
    assert client.get(f"{SESSIONS}/vs-nope", headers=nurse).status_code == 404
    assert client.get(SESSIONS, params={"patient_id": PATIENT}, headers=nurse).json() == []


def test_list_is_newest_first(client, nurse, at, worker):
    first = start(client, nurse)["session_id"]
    move(client, worker, first, "failed", error="microphone lost")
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
    start(client, nurse, other_patient(client, nurse))  # another patient is fine


def test_database_allows_one_active_session_per_patient(client, nurse, at, raw_db):
    start(client, nurse)
    insert = (
        "INSERT INTO voice_sessions (session_id, patient_id, mode, language, status, created_by, created_at, "
        "expires_at) VALUES ($1, $2, 'cascade', 'th', $3, 'nurse-demo', now(), now())"
    )
    with pytest.raises(asyncpg.UniqueViolationError, match="uq_voice_sessions_one_active"):
        raw_db(insert, "vs-raw-1", PATIENT, "active")
    raw_db(insert, "vs-raw-2", PATIENT, "expired")  # only active sessions count
    with pytest.raises(asyncpg.CheckViolationError):
        raw_db(insert, "vs-raw-3", PATIENT, "completed")  # completed needs result_item_id


def test_bad_request_body_is_422(client, nurse, at):
    for body in ({"patient_id": PATIENT, "mode": "telepathy"}, {"patient_id": PATIENT, "language": "x" * 33}, {}):
        assert client.post(SESSIONS, json=body, headers=nurse).status_code == 422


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

    # Reading again changes nothing.
    listed = client.get(SESSIONS, params={"patient_id": PATIENT}, headers=nurse).json()
    assert listed[0]["status"] == "expired" and listed[0]["token"] is None
    assert len(voice_events(db_rows)) == 2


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
    at(T0 + TTL + timedelta(minutes=1))
    code, body = move(client, worker, s, "extracting")
    assert code == 409 and body["code"] == "bad_transition"
    assert db_rows("SELECT status FROM voice_sessions") == [{"status": "expired"}]  # the expiry is kept
    assert len(voice_events(db_rows)) == 2


# ---------------------------------------------------------------- tokens


def test_livekit_token_claims(client, nurse, at):
    secret = "lk-test-secret-" + "s" * 32
    client.app.state.token_minter = LiveKitMinter("wss://lk.example.test", "APIkey123", secret)
    s = start(client, nurse)
    assert s["server_url"] == "wss://lk.example.test"
    claims = jwt.decode(s["token"], secret, algorithms=["HS256"], options={"verify_nbf": False, "verify_exp": False})
    assert claims == {
        "iss": "APIkey123",
        "sub": "nurse-demo",
        "nbf": int(T0.timestamp()),
        "exp": int((T0 + TTL).timestamp()),
        "video": {"roomJoin": True, "room": f"medx-voice-{s['session_id']}"},
    }
    with pytest.raises(jwt.InvalidSignatureError):
        jwt.decode(s["token"], "another-secret-" + "x" * 32, algorithms=["HS256"], options={"verify_exp": False})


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


# ---------------------------------------------------------------- the worker's lifecycle


def test_full_lifecycle(client, nurse, at, worker, db_rows):
    s = start(client, nurse)["session_id"]
    at(T0 + timedelta(minutes=4))
    code, body = move(client, worker, s, "extracting")
    assert code == 200 and body["status"] == "extracting" and body["token"] is None
    assert client.get(f"{SESSIONS}/{s}", headers=nurse).json()["token"] is None  # no token once not active

    assert client.post("/patients/" + PATIENT + "/items", json=voice_text(), headers=worker).status_code == 201
    at(T0 + timedelta(minutes=5))
    usage = {"audio_seconds": 180.5, "asr_seconds": 12.0, "llm_tokens_in": 900, "llm_tokens_out": 300,
             "tts_characters": 1200, "asr_model": "whisper-th", "llm_model": "qwen3.5-9b", "tts_model": "tts-th"}
    code, body = move(client, worker, s, "completed", result_item_id="it-voice-2", usage=usage)
    assert code == 200 and body["status"] == "completed" and body["result_item_id"] == "it-voice-2"
    VoiceSession.model_validate(body)

    [row] = db_rows("SELECT status, result_item_id, ended_at FROM voice_sessions")
    assert row == {"status": "completed", "result_item_id": "it-voice-2", "ended_at": T0 + timedelta(minutes=5)}
    assert voice_events(db_rows) == [s] * 3
    assert [r[0] for r in usage_rows(db_rows)] == ["minted", "extracting", "completed"]
    assert usage_rows(db_rows)[1] == ("extracting", "voice-test")
    actions = [r["action"] for r in db_rows("SELECT action FROM audit_log WHERE target_id = $1 ORDER BY id", s)]
    assert actions == ["voice_session_created", "voice_session_extracting", "voice_session_completed"]
    [entry] = db_rows("SELECT detail FROM audit_log WHERE action = 'voice_session_completed'")
    assert '"actor_kind": "service"' in entry["detail"]


@pytest.mark.parametrize("from_extracting", [False, True])
def test_fail_from_active_or_extracting(client, nurse, at, worker, from_extracting):
    s = start(client, nurse)["session_id"]
    if from_extracting:
        assert move(client, worker, s, "extracting")[0] == 200
    code, body = move(client, worker, s, "failed", error="ASR timed out")
    assert code == 200 and body["status"] == "failed" and body["error"] == "ASR timed out"
    # A new session can start once the old one is no longer active.
    start(client, nurse)


def test_illegal_transitions_are_409(client, nurse, at, worker, db_rows):
    s = start(client, nurse)["session_id"]
    assert move(client, worker, s, "completed", result_item_id="it-intake")[1]["code"] == "bad_transition"
    move(client, worker, s, "extracting")
    move(client, worker, s, "completed", result_item_id="it-intake")
    for status, extra in (("extracting", {}), ("failed", {"error": "late"})):
        code, body = move(client, worker, s, status, **extra)
        assert (code, body["code"]) == (409, "bad_transition")

    f = start(client, nurse)["session_id"]
    move(client, worker, f, "failed", error="boom")
    assert move(client, worker, f, "extracting")[0] == 409
    assert move(client, worker, f, "completed", result_item_id="it-intake")[0] == 409
    assert db_rows("SELECT status FROM voice_sessions WHERE session_id = $1", f) == [{"status": "failed"}]


def test_repeats_are_idempotent(client, nurse, at, worker, db_rows):
    s = start(client, nurse)["session_id"]
    assert move(client, worker, s, "extracting")[0] == 200
    counts = (len(voice_events(db_rows)), len(usage_rows(db_rows)))
    assert move(client, worker, s, "extracting")[0] == 200
    assert move(client, worker, s, "completed", result_item_id="it-intake")[0] == 200
    assert move(client, worker, s, "completed", result_item_id="it-intake")[0] == 200
    assert (len(voice_events(db_rows)), len(usage_rows(db_rows))) == (counts[0] + 1, counts[1] + 1)
    code, body = move(client, worker, s, "completed", result_item_id="it-home-meds")
    assert (code, body["code"]) == (409, "bad_transition")

    f = start(client, nurse)["session_id"]
    assert move(client, worker, f, "failed", error="boom")[0] == 200
    assert move(client, worker, f, "failed", error="boom")[0] == 200
    assert move(client, worker, f, "failed", error="other")[0] == 409
    assert voice_events(db_rows).count(f) == 2


def test_result_item_must_be_this_patients_clinical_text(client, nurse, at, worker, db_rows):
    s = start(client, nurse)["session_id"]
    move(client, worker, s, "extracting")
    other = other_patient(client, nurse)
    elsewhere = voice_text("it-voice-other", patient_id=other)
    assert client.post(f"/patients/{other}/items", json=elsewhere, headers=worker).status_code == 201
    for item_id, why in (("it-missing", "not found"), ("it-voice-other", "another patient"),
                         ("it-vitals", "not a ClinicalText")):
        code, body = move(client, worker, s, "completed", result_item_id=item_id)
        assert (code, body["code"]) == (422, "bad_result_item") and why in body["detail"]
    assert db_rows("SELECT status FROM voice_sessions") == [{"status": "extracting"}]


@pytest.mark.parametrize(
    "body",
    [
        {"status": "completed"},
        {"status": "failed"},
        {"status": "failed", "error": ""},
        {"status": "failed", "error": "   "},  # would be stored, then fail the contract on every read
        {"status": "extracting", "error": "no"},
        {"status": "extracting", "result_item_id": "it-intake"},
        {"status": "active"},
        {"status": "expired"},
        {"status": "extracting", "usage": {"audio_seconds": -1}},
        {"status": "extracting", "usage": {"llm_tokens_in": -5}},
        {"status": "extracting", "usage": {"surprise": 1}},
    ],
)
def test_bad_status_body_is_422(client, nurse, at, worker, body):
    s = start(client, nurse)["session_id"]
    assert client.post(status_url(s), json=body, headers=worker).status_code == 422


def test_unknown_session_is_404_for_the_worker(client, worker):
    assert move(client, worker, "vs-nope", "extracting")[0] == 404


def test_status_route_needs_the_voice_sessions_scope(client, nurse, at, settings, capsys):
    s = start(client, nurse)["session_id"]
    r = client.post(status_url(s), json={"status": "extracting"}, headers=login(client, "admin-demo"))
    assert r.status_code == 403 and r.json()["code"] == "service_only"
    for name, kind, scope in (("graph-x", "case_graph", []), ("voice-items", "voice_agent", ["--scope", "items:voice"])):
        code, out, err = cli(capsys, settings, "create-service", "--name", name, "--kind", kind, *scope)
        assert code == 0, err
        r = client.post(status_url(s), json={"status": "extracting"}, headers={"Authorization": f"Bearer {out.strip()}"})
        assert r.status_code == 403 and r.json()["code"] == "forbidden"


# ---------------------------------------------------------------- usage log


def test_usage_log_and_totals(client, nurse, at, worker):
    s = start(client, nurse)["session_id"]
    move(client, worker, s, "extracting", usage={"audio_seconds": 60, "asr_seconds": 4.5})
    at(T0 + timedelta(minutes=2))
    move(client, worker, s, "completed", result_item_id="it-intake",
         usage={"llm_tokens_in": 100, "llm_tokens_out": 40, "tts_characters": 500, "llm_model": "qwen3.5-9b"})
    other = other_patient(client, nurse)
    at(T0 + timedelta(minutes=3))
    o = start(client, nurse, other)["session_id"]
    move(client, worker, o, "failed", error="boom", usage={"audio_seconds": 5})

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
    window = {"since": (T0 + timedelta(minutes=2)).isoformat(), "until": (T0 + timedelta(minutes=3)).isoformat()}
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
