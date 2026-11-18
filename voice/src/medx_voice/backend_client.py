"""The worker's calls to the MedX backend, behind one small Protocol (`SessionBackend`).

The worker makes these backend calls (voice/README.md, "Backend endpoints"). Every write after `claim`
carries the lease generation, and the backend refuses a stale one, so a worker that lost its lease can't
change the session:

- `read_session(session_id)`: the token-free session record (`policy.SessionRecord`): patient_id,
  data_policy, expires_at, room, speaker_identity, status. The only source of those values.
- `claim(session_id, worker_id)`: take the session's lease; returns its generation. Raises `AlreadyClaimed`
  if another worker holds it (the losing duplicate then touches nothing).
- `extracting(session_id, generation, usage)`: the conversation is over, extraction runs. Needed because the
  backend refuses changes to an `active` session after `expires_at`, and `extracting` doesn't expire.
- `finalize(session_id, generation, item, usage)`: atomically save the intake ClinicalText, enqueue the graph
  and complete the session. Idempotent: the same call again returns the same committed result.
- `fail(session_id, generation, code, usage)`: end the session `failed` with a short error code.

`BackendClient` is the HTTP implementation, on the backend's internal endpoints
(`/internal/voice/sessions/{id}`, `/claim`, `/status`, `/finalize`; backend/src/medx_backend/api/voice.py,
checked end to end by backend/tests/test_voice_worker_contract.py). Auth is the `voice_agent` service token
from `MEDX_VOICE_SERVICE_TOKEN`, never a staff login.

**Retries are safe by construction.** The item id is derived from the session id (`item_id_for`), the body is
serialised once per call and resent unchanged on every attempt, and the backend treats a repeated call as a
no-op. Retried: connection errors, timeouts, lost responses, 429 and 5xx. Not retried: any other 4xx.

**Logs and errors hold codes only:** HTTP status, the backend's `code` and exception type names, never the
backend's `detail` text and never transcript text.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Protocol

import httpx
from medx_contracts.data import ClinicalText
from pydantic import SecretStr, ValidationError

from .policy import SessionRecord

log = logging.getLogger("medx_voice.backend")

RETRY_STATUS = {429, 500, 502, 503, 504}
_SAFE_CODE = re.compile(r"^[a-z0-9_]{1,64}$")
INVALID_CODE = "invalid_code"


def safe_code(code: object) -> str | None:
    """A backend (or Gateway) error code fit for logs: `^[a-z0-9_]{1,64}$`, else `invalid_code`. None stays None.
    A code is the only thing read from an error reply, so nothing else from it can reach a log line."""
    if code is None:
        return None
    return code if isinstance(code, str) and _SAFE_CODE.fullmatch(code) else INVALID_CODE


def item_id_for(session_id: str) -> str:
    """The intake item's id: one per session, so every retry and every duplicate job names the same item."""
    return f"{session_id}-intake"


class BackendError(RuntimeError):
    """A backend call failed. The message holds the HTTP status and the backend's error code only."""

    def __init__(self, message: str, *, status: int | None = None, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class SessionConflict(BackendError):
    """409: the session moved on without us (expired, failed, completed), or the item id holds another item."""


class AlreadyClaimed(SessionConflict):
    """Another worker holds the session's lease. This job is the losing duplicate."""


class LeaseLost(SessionConflict):
    """Our generation is stale: the lease was taken over. Nothing we write is accepted."""


@dataclass(frozen=True)
class Usage:
    audio_seconds: float | None = None
    asr_seconds: float | None = None
    llm_tokens_in: int | None = None
    llm_tokens_out: int | None = None
    tts_characters: int | None = None
    asr_model: str | None = None
    llm_model: str | None = None
    tts_model: str | None = None

    def body(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in self.__dict__.items():
            if v is None:
                continue
            if isinstance(v, float):
                v = round(max(v, 0.0), 3)
            if isinstance(v, str):
                v = v[:128]
            out[k] = v
        return out


@dataclass(frozen=True)
class FinalizeResult:
    """What the backend committed: the item, the graph it enqueued (if any) and the session status."""

    item_id: str
    graph_id: str | None = None
    status: str = "completed"


class SessionBackend(Protocol):
    """The backend calls the worker needs. `BackendClient` is the HTTP one; tests use fakes."""

    async def read_session(self, session_id: str) -> SessionRecord: ...

    async def claim(self, session_id: str, worker_id: str) -> int: ...

    async def extracting(self, session_id: str, generation: int, usage: Usage | None = None) -> None: ...

    async def finalize(self, session_id: str, generation: int, item: ClinicalText,
                       usage: Usage | None = None) -> FinalizeResult: ...

    async def fail(self, session_id: str, generation: int, code: str, usage: Usage | None = None) -> None: ...

    async def aclose(self) -> None: ...


class BackendClient:
    def __init__(self, base_url: str, token: SecretStr, *, http: httpx.AsyncClient | None = None,
                 timeout_s: float = 10.0, max_attempts: int = 4, backoff_s: float = 0.5) -> None:
        if not token.get_secret_value():
            raise ValueError("MEDX_VOICE_SERVICE_TOKEN is empty")
        self._base = base_url.rstrip("/")
        self._token = token
        self._own_http = http is None
        self._http = http or httpx.AsyncClient(timeout=timeout_s, follow_redirects=False, trust_env=False)
        self.max_attempts = max_attempts
        self.backoff_s = backoff_s

    def __repr__(self) -> str:
        return f"BackendClient(base_url={self._base!r})"

    async def aclose(self) -> None:
        if self._own_http:
            await self._http.aclose()

    # ------------------------------------------------------------ transport

    async def _send(self, method: str, path: str, body: bytes | None, *, request_id: str) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self._token.get_secret_value()}", "X-Request-ID": request_id}
        if body is not None:
            headers["Content-Type"] = "application/json"
        last_status: int | None = None
        last_type = "none"
        for attempt in range(1, self.max_attempts + 1):
            try:
                r = await self._http.request(method, f"{self._base}{path}", content=body, headers=headers)
            except httpx.TransportError as e:  # connect/read errors, timeouts, a response lost on the way back
                last_type, last_status = type(e).__name__, None
                log.warning("%s %s attempt %d: %s", method, path, attempt, last_type)
            else:
                if r.status_code not in RETRY_STATUS:
                    return r
                last_type, last_status = "HTTP", r.status_code
                log.warning("%s %s attempt %d: HTTP %d", method, path, attempt, r.status_code)
            if attempt < self.max_attempts:
                await asyncio.sleep(self.backoff_s * 2 ** (attempt - 1))
        raise BackendError(f"{method} {path} failed after {self.max_attempts} attempts: {last_type}"
                           + (f" {last_status}" if last_status else ""), status=last_status)

    @staticmethod
    def _code(r: httpx.Response) -> str | None:
        """The backend's error code, if it matches `^[a-z0-9_]{1,64}$` (else `invalid_code`). Its `detail` text
        is never read into logs or exceptions."""
        try:
            code = r.json().get("code")
        except (ValueError, AttributeError):
            return None
        return safe_code(code)

    def _raise(self, r: httpx.Response, what: str) -> None:
        code = self._code(r)
        message = f"{what}: HTTP {r.status_code}" + (f" {code}" if code else "")
        if r.status_code == 409:
            if code in ("already_claimed", "lease_held"):
                raise AlreadyClaimed(message, status=409, code=code)
            if code in ("stale_generation", "lease_lost"):
                raise LeaseLost(message, status=409, code=code)
            raise SessionConflict(message, status=409, code=code)
        raise BackendError(message, status=r.status_code, code=code)

    def _session_path(self, session_id: str, suffix: str = "") -> str:
        return f"/internal/voice/sessions/{session_id}{suffix}"

    # ------------------------------------------------------------ the SessionBackend calls

    async def read_session(self, session_id: str) -> SessionRecord:
        r = await self._send("GET", self._session_path(session_id), None, request_id=f"{session_id}-read")
        if r.status_code != 200:
            self._raise(r, "read_session")
        try:
            return SessionRecord.model_validate(r.json())
        except (ValueError, ValidationError):
            raise BackendError("read_session: malformed session record", status=200,
                               code="bad_session_record") from None

    async def claim(self, session_id: str, worker_id: str) -> int:
        r = await self._send("POST", self._session_path(session_id, "/claim"), _json({"worker_id": worker_id}),
                             request_id=f"{session_id}-claim-{worker_id}")
        if r.status_code != 200:
            self._raise(r, "claim")
        try:
            generation = r.json()["generation"]
        except (ValueError, KeyError, TypeError):
            generation = None
        if not isinstance(generation, int) or isinstance(generation, bool) or generation < 1:
            raise BackendError("claim: no lease generation in the reply", status=200, code="bad_claim_reply")
        return generation

    async def _status(self, session_id: str, generation: int, status: str, *, error: str | None = None,
                      usage: Usage | None = None) -> None:
        body: dict[str, Any] = {"status": status, "generation": generation}
        if error is not None:
            body["error"] = error[:64]
        if usage is not None and (u := usage.body()):
            body["usage"] = u
        r = await self._send("POST", self._session_path(session_id, "/status"), _json(body),
                             request_id=f"{session_id}-{status}-{generation}")
        if r.status_code != 200:
            self._raise(r, f"status {status}")

    async def extracting(self, session_id: str, generation: int, usage: Usage | None = None) -> None:
        await self._status(session_id, generation, "extracting", usage=usage)

    async def fail(self, session_id: str, generation: int, code: str, usage: Usage | None = None) -> None:
        await self._status(session_id, generation, "failed", error=code, usage=usage)

    async def finalize(self, session_id: str, generation: int, item: ClinicalText,
                       usage: Usage | None = None) -> FinalizeResult:
        body: dict[str, Any] = {"generation": generation, "item": item.model_dump(mode="json")}
        if usage is not None and (u := usage.body()):
            body["usage"] = u
        r = await self._send("POST", self._session_path(session_id, "/finalize"), _json(body),
                             request_id=f"{session_id}-finalize-{generation}")
        if r.status_code not in (200, 201):
            self._raise(r, "finalize")
        try:
            p = r.json()
            return FinalizeResult(item_id=str(p.get("item_id") or item.item_id), graph_id=p.get("graph_id"),
                                  status=str(p.get("status") or "completed"))
        except (ValueError, AttributeError):
            return FinalizeResult(item_id=item.item_id)


def _json(body: dict[str, Any]) -> bytes:
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()
