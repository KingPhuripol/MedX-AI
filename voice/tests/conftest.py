"""Fakes for the voice worker tests. No network: sockets are blocked, HTTP goes through httpx.MockTransport,
the room is a fake transport, the backend is a fake of the proposed internal endpoints (read, claim, status,
finalize, with lease generations), and the Gateway is the real one over a fake OpenAI-compatible endpoint.
All data is synthetic."""

from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from medx_contracts.common import DataPolicy
from medx_contracts.nodes import ProviderKind
from medx_gateway import Gateway, MemoryCallSink, ProviderConfig, ProviderRegistry
from medx_gateway.registry import EXTERNAL_TEXT_TASKS, LLM_TEXT_TASKS, NO_THINKING
from pydantic import SecretStr

from medx_voice.backend_client import BackendClient
from medx_voice.config import LiveKitSettings, VoiceSettings
from medx_voice.policy import SessionRecord
from medx_voice.session import Heard, IntakeSession, PatientLeft, run_job
from medx_voice.tts import Line

SESSION_ID = "vs-0123456789ab"
PATIENT_ID = "p-demo-001"
ROOM = f"medx-voice-{SESSION_ID}"
SPEAKER = "patient-p-demo-001"
OWN = "own-test"
EXTERNAL = "external-test"
VLLM_URL = "http://vllm.test/v1"
EXT_URL = "http://external.test/v1"
TOKEN = SecretStr("mxs_test_not_a_real_token")
BACKEND_URL = "http://backend.test"
LIVEKIT_URL = "ws://livekit.test:7880"
EGRESS_ALLOWLIST = [BACKEND_URL, LIVEKIT_URL]
"""local_only sessions may only use LiveKit and backend URLs on MEDX_VOICE_LOCAL_ONLY_ALLOWLIST."""


# ---------------------------------------------------------------- isolation


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch) -> None:
    """No sockets, no .env files, no keys from the developer's environment."""

    def refuse(self, address, *args, **kwargs):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            raise OSError(f"network access in tests: {address!r}")
        return real_connect(self, address, *args, **kwargs)

    real_connect = socket.socket.connect
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    for settings in (VoiceSettings, LiveKitSettings):
        monkeypatch.setitem(settings.model_config, "env_file", None)
    import os

    for name in list(os.environ):
        if name.startswith(("MEDX_VOICE_", "MEDX_LIVEKIT_", "MEDX_GATEWAY_")) or name in ("PAXA_API_KEY",
                                                                                            "CUDA_VISIBLE_DEVICES"):
            monkeypatch.delenv(name)


def settings(**kw: Any) -> VoiceSettings:
    base: dict[str, Any] = {
        "turn_timeout_s": 0.3, "rejoin_grace_s": 0.0, "join_timeout_s": 0.5, "expiry_margin_s": 0.0,
        "time_budget_s": 10.0, "max_turns": 12, "extraction_provider": OWN, "http_backoff_s": 0.0,
        "tts": "text", "stt": "typhoon", "asr_correction": False,  # test_correction.py turns it on
    }
    base.update(kw)
    return VoiceSettings(**base)


def session_info(*, policy: DataPolicy | None = DataPolicy.LOCAL_ONLY, ttl_s: float = 600.0,
                 speaker: str | None = SPEAKER, room: str = ROOM, status: str = "active",
                 encounter: str | None = None) -> SessionRecord:
    return SessionRecord(session_id=SESSION_ID, patient_id=PATIENT_ID, room=room, speaker_identity=speaker,
                         expires_at=datetime.now(UTC) + timedelta(seconds=ttl_s), data_policy=policy, status=status,
                         encounter_id=encounter)


# ---------------------------------------------------------------- backend


class FakeBackend:
    """The proposed internal endpoints, with the backend's lease, idempotency and lifecycle rules:
    GET /internal/voice/sessions/{id}, POST .../claim, POST .../status, POST .../finalize."""

    def __init__(self, record: SessionRecord | None = None) -> None:
        self.record = record or session_info()
        self.expires_at = self.record.expires_at
        self.items: dict[str, dict] = {}
        self.status = self.record.status
        self.result_item_id: str | None = None
        self.error: str | None = None
        self.generation = 0
        self.holder: str | None = None
        self.claims: list[str] = []
        self.changes: list[dict] = []
        self.requests: list[httpx.Request] = []
        self.lose_once: set[str] = set()
        """Paths whose first request is processed but whose response is lost."""
        self.extracting_s = 120.0
        """The backend's MEDX_VOICE_EXTRACTING_SECONDS: `extracting` sets the deadline this far ahead."""
        self.extracting_deadline: datetime | None = None
        self.on_finalize: Callable[[], None] | None = None

    def expire_lease(self) -> None:
        """The server-side lease timed out (e.g. the first worker went silent)."""
        self.holder = None

    def _path(self, suffix: str = "") -> str:
        return f"/internal/voice/sessions/{SESSION_ID}{suffix}"

    def _expire(self) -> None:
        if self.status == "active" and datetime.now(UTC) >= self.expires_at:
            self.status = "expired"

    def _stale(self, body: dict) -> httpx.Response | None:
        if body.get("generation") != self.generation or self.generation == 0:
            return httpx.Response(409, json={"detail": "stale lease", "code": "stale_generation"})
        return None

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        assert request.headers["authorization"] == f"Bearer {TOKEN.get_secret_value()}"
        if path == self._path() and request.method == "GET":
            self._expire()
            body = self.record.model_dump(mode="json")
            body["status"] = self.status
            body["generation"] = self.generation or None
            body["extracting_deadline"] = self.extracting_deadline.isoformat() if self.extracting_deadline else None
            return httpx.Response(200, json=body)
        body = json.loads(request.content) if request.content else {}
        if path == self._path("/claim"):
            self._expire()
            if self.status != "active":
                return httpx.Response(409, json={"detail": f"is {self.status}", "code": "bad_transition"})
            worker = body["worker_id"]
            if self.holder not in (None, worker):
                return httpx.Response(409, json={"detail": "held by another worker", "code": "already_claimed"})
            if self.holder != worker:
                self.generation += 1
                self.holder = worker
                self.claims.append(worker)
            return httpx.Response(200, json={"generation": self.generation})
        if path == self._path("/status"):
            if (stale := self._stale(body)) is not None:
                return stale
            target = body["status"]
            self._expire()
            if self.status == target:
                if self.error == body.get("error"):
                    return httpx.Response(200, json={"status": self.status})
                return httpx.Response(409, json={"detail": "other details", "code": "bad_transition"})
            allowed = {"extracting": {"active"}, "failed": {"active", "extracting"}}
            if self.status not in allowed[target]:
                return httpx.Response(409, json={"detail": f"is {self.status}", "code": "bad_transition"})
            self.status = target
            self.error = body.get("error")
            if target == "extracting":
                self.extracting_deadline = datetime.now(UTC) + timedelta(seconds=self.extracting_s)
            self.changes.append(body)
            return httpx.Response(200, json={"status": self.status})
        if path == self._path("/finalize"):
            if (stale := self._stale(body)) is not None:
                return stale
            if self.on_finalize is not None:
                self.on_finalize()
            item = body["item"]
            stored = self.items.get(item["item_id"])
            if stored is not None and stored != item:
                return httpx.Response(409, json={"detail": "id used by a different item", "code": "id_conflict"})
            result = {"item_id": item["item_id"], "graph_id": "g-test", "status": "completed"}
            if self.status == "completed" and stored == item:
                return httpx.Response(200, json=result)  # idempotent repeat
            if self.status != "extracting":
                return httpx.Response(409, json={"detail": f"is {self.status}", "code": "bad_transition"})
            self.items[item["item_id"]] = item
            self.status, self.result_item_id = "completed", item["item_id"]
            self.changes.append({"status": "completed", "result_item_id": item["item_id"],
                                 "usage": body.get("usage", {})})
            return httpx.Response(200, json=result)
        return httpx.Response(404, json={"detail": "not found", "code": None})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        response = self._handle(request)
        if request.url.path in self.lose_once:
            self.lose_once.discard(request.url.path)
            raise httpx.ReadError("connection reset before the response arrived", request=request)
        return response

    def client(self) -> BackendClient:
        http = httpx.AsyncClient(transport=httpx.MockTransport(self), trust_env=False)
        return BackendClient(BACKEND_URL, TOKEN, http=http, backoff_s=0.0)

    def statuses(self) -> list[str]:
        return [c["status"] for c in self.changes]


# ---------------------------------------------------------------- Gateway over a fake vLLM endpoint


def completion(content: str) -> dict:
    return {"id": "chatcmpl-test", "object": "chat.completion", "created": 0, "model": "test-model",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 80, "total_tokens": 200}}


class FakeModel:
    """Replies from a list (one per request, the last one repeats). Records every request.

    The meaning check (meaning.py) is answered apart from the list: `affirmed` for every statement unless
    `verdicts` says otherwise for its id, or `check_reply` (raw text) replaces the whole answer. Its requests are
    in `checks`; `requests` holds only the others."""

    def __init__(self, replies: list[str], verdicts: dict[str, str] | None = None,
                 check_reply: str | None = None) -> None:
        self.replies = replies
        self.verdicts = verdicts or {}
        self.check_reply = check_reply
        self.requests: list[httpx.Request] = []
        self.checks: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        fmt = (body.get("response_format") or {}).get("json_schema") or {}
        if fmt.get("name") == "voice_meaning_check":
            self.checks.append(request)
            if self.check_reply is not None:
                return httpx.Response(200, json=completion(self.check_reply))
            ids = fmt["schema"]["properties"]["verdicts"]["items"]["properties"]["id"]["enum"]
            verdicts = [{"id": i, "verdict": self.verdicts.get(i, "affirmed")} for i in ids]
            return httpx.Response(200, json=completion(json.dumps({"verdicts": verdicts})))
        self.requests.append(request)
        return httpx.Response(200, json=completion(self.replies[min(len(self.requests), len(self.replies)) - 1]))


def make_gateway(model: FakeModel) -> Gateway:
    common = {"api_key": "sk-test-not-real", "params": {"temperature": 0.0}, "timeout_s": 5.0}
    registry = ProviderRegistry([
        ProviderConfig(name=OWN, kind=ProviderKind.OWN_MODEL, model="own/model", revision="own-rev-1",
                       tasks=LLM_TEXT_TASKS, extra_body=NO_THINKING, base_url=VLLM_URL, **common),
        ProviderConfig(name=EXTERNAL, kind=ProviderKind.EXTERNAL_MODEL, model="ext/model", revision="ext-rev-1",
                       tasks=EXTERNAL_TEXT_TASKS, base_url=EXT_URL, **common),
    ], external_allowlist=[EXT_URL], local_only_allowlist=[VLLM_URL])
    http = httpx.AsyncClient(transport=httpx.MockTransport(model), trust_env=False)
    return Gateway(registry, MemoryCallSink(), http_client=http)


# ---------------------------------------------------------------- room

HANG = object()
"""A listen() that never gets an answer (until its caller times it out)."""


class FakeRoom:
    def __init__(self) -> None:
        self.closed = 0
        self.connected: list[str] = []


class FakeTransport:
    """Scripted patient. Each listen() takes the next answer: text (a final), a Heard, None (silence), a
    PatientLeft to raise, or HANG. `pending` is what drain() returns. `rejoin` answers wait_rejoin()."""

    def __init__(self, answers: list[Any], *, room: FakeRoom | None = None, job: str = "job-1", joins: bool = True,
                 rejoin: bool = False) -> None:
        self.answers = list(answers)
        self.room = room or FakeRoom()
        self.job = job
        self.joins = joins
        self.rejoin = rejoin
        self.present = False
        self.pending: Heard | None = None
        self.spoken: list[Line] = []
        self.audio_seconds = 12.5
        self.asr_seconds = 1.5
        self.asr_model: str | None = "typhoon-asr-realtime"
        self.tts_characters = 0
        self.tts_model: str | None = "text-only"
        self.on_listen: Callable[[], None] | None = None
        self.listening = True
        self.events: list[str] = []
        """say:<key>, stop_listening, close_room (and whatever a test adds), in order."""

    async def wait_for_patient(self, timeout: float) -> bool:
        self.present = self.joins
        return self.joins

    async def speak(self, line: Line) -> None:
        self.spoken.append(line)
        self.events.append(f"say:{line.key}")

    async def listen(self, timeout: float) -> Heard | None:
        if self.on_listen is not None:
            self.on_listen()
        if not self.answers:
            await asyncio.sleep(timeout)
            return None
        answer = self.answers.pop(0)
        if answer is HANG:
            await asyncio.Event().wait()
        if isinstance(answer, PatientLeft):
            self.present = False
            raise answer
        if isinstance(answer, str):
            return Heard(final=answer)
        return answer

    def drain(self) -> Heard | None:
        heard, self.pending = self.pending, None
        return heard

    async def wait_rejoin(self, timeout: float) -> bool:
        self.present = self.rejoin
        return self.rejoin

    def patient_present(self) -> bool:
        return self.present

    async def stop_listening(self) -> None:
        self.listening = False
        self.events.append("stop_listening")

    async def close_room(self) -> None:
        self.listening = False
        self.room.closed += 1
        self.events.append("close_room")

    def said(self) -> list[str]:
        return [line.key for line in self.spoken]


class FakeJob:
    """`session.JobHandle`: records whether the job connected, deleted the room or shut down."""

    def __init__(self, transport: FakeTransport, *, start_error: Exception | None = None,
                 livekit_urls: tuple[str, ...] = (LIVEKIT_URL,)) -> None:
        self.transport = transport
        self.livekit_urls = livekit_urls
        self.start_error = start_error
        self.connected_with: SessionRecord | None = None
        self.deleted = 0
        self.shutdowns: list[str] = []

    async def connect(self, record: SessionRecord) -> FakeTransport:
        if self.start_error is not None:
            raise self.start_error
        self.connected_with = record
        self.transport.room.connected.append(self.transport.job)
        return self.transport

    async def delete_room(self) -> None:
        self.deleted += 1
        self.transport.room.closed += 1

    def shutdown(self, reason: str) -> None:
        self.shutdowns.append(str(reason))


def make_session(answers: list[Any], *, backend: FakeBackend | None = None, gateway: Gateway | None = None,
                 info: SessionRecord | None = None, transport: FakeTransport | None = None, generation: int = 1,
                 **kw: Any) -> tuple[IntakeSession, FakeTransport, FakeBackend]:
    """A claimed session (the backend's lease is already held with `generation`)."""
    info = info or session_info()
    backend = backend or FakeBackend(info)
    if backend.generation == 0:
        backend.generation, backend.holder = generation, "job-1"
    transport = transport or FakeTransport(answers)
    return IntakeSession(info, settings(**kw), transport, backend.client(), gateway, generation), transport, backend


async def start_job(transport: FakeTransport, backend: FakeBackend, *, gateway: Gateway | None = None,
                    worker: str = "medx-agent-job-1", room: str = ROOM, session_id: str = SESSION_ID,
                    job: FakeJob | None = None, **kw: Any):
    job = job or FakeJob(transport)
    kw.setdefault("local_only_allowlist", EGRESS_ALLOWLIST)
    outcome = await run_job(session_id, room, worker, settings(**kw), backend.client(), job, gateway,
                            backend_url=BACKEND_URL)
    return outcome, job
