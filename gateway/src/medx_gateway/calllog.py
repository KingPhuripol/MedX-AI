"""Model-call log (Sem1 R70): every attempt is recorded through a `CallSink`.

Two steps per attempt:
1. `start(attempt)` is awaited, and must have persisted, before any request leaves the process.
   If it raises, nothing is sent.
2. `finish(call_id, outcome)` records how it ended.
A start without a finish means the outcome is unknown (e.g. the process died mid-call).
Refusals (policy, revision pin, unsupported input) are recorded as blocked attempts:
`egress=False` and status `refused`.

Records hold ids, link fields, Provider identity, policy, timing, token usage and a safe error code.
They never hold prompt or reply text, credentials or Provider exception text: only hashes, ids,
error types and codes. The deployed sink is Postgres (backend); this module has the protocol plus
memory and JSONL sinks for tests and local development. No SQLAlchemy here.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import threading
import time
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, Self, runtime_checkable

from medx_contracts.common import DataPolicy, stable_hash
from medx_contracts.nodes import ProviderKind
from pydantic import BaseModel, ConfigDict, Field

from .errors import CallLogError, GatewayError

MAX_ERROR_CHARS = 500


class CallStatus(StrEnum):
    OK = "ok"
    INVALID_OUTPUT = "invalid_output"
    """The Provider answered, but the reply failed validation."""
    TIMEOUT = "timeout"
    ERROR = "error"
    """HTTP or connection error, or a rules handler that raised."""
    REFUSED = "refused"
    """Blocked before any request (policy, revision pin, unsupported, bad input); nothing was sent."""
    CANCELLED = "cancelled"
    """The awaiting task was cancelled (e.g. an Executor timeout) before the call finished."""


class FinishReason(StrEnum):
    """The only finish_reason values the log stores; anything else a Provider sends becomes `other`."""

    STOP = "stop"
    LENGTH = "length"
    CONTENT_FILTER = "content_filter"
    TOOL_CALLS = "tool_calls"
    OTHER = "other"


def normalize_finish_reason(value: object) -> FinishReason | None:
    if value is None:
        return None
    if value == "function_call":
        return FinishReason.TOOL_CALLS
    try:
        return FinishReason(value)
    except ValueError:
        return FinishReason.OTHER


_NUMERIC_PARAMS = frozenset({"temperature", "top_p", "max_tokens", "seed", "presence_penalty", "frequency_penalty"})
_NAME_PARAMS = frozenset({"prompt_version", "response_schema"})
_HASH_PARAMS = frozenset({"response_schema_sha256", "extra_body_sha256", "stop_sha256"})
_RESPONSE_FORMATS = frozenset({"json_schema", "json_object", "text"})
_SAFE_NAME = re.compile(r"[A-Za-z0-9_.:@+/-]{1,128}")
_SHA256 = re.compile(r"[0-9a-f]{64}")


def safe_name(value: object) -> str | None:
    """`value` if it is a short plain name (letters, digits, `_.:@+/-`, at most 128 chars), else None."""
    return value if isinstance(value, str) and _SAFE_NAME.fullmatch(value) else None


def safe_params(params: dict[str, Any] | None) -> dict[str, Any]:
    """The params a call record may hold: an allowlist of keys, each with a value of a fixed shape.

    Numeric sampling keys keep numbers only; `prompt_version` and `response_schema` keep short names;
    `response_format` keeps its type (json_schema / json_object / text / other); `stop` and `extra_body` are kept
    as sha256. Every other key and every value of the wrong shape is dropped, so no caller-supplied text lands
    in the log.
    """
    out: dict[str, Any] = {}
    for k, v in (params or {}).items():
        if k in _NUMERIC_PARAMS:
            if isinstance(v, bool | int | float):
                out[k] = v
        elif k in _NAME_PARAMS:
            if isinstance(v, str) and _SAFE_NAME.fullmatch(v):
                out[k] = v
        elif k in _HASH_PARAMS:
            if isinstance(v, str) and _SHA256.fullmatch(v):
                out[k] = v
        elif k == "response_format":
            t = v.get("type") if isinstance(v, dict) else v
            out[k] = t if t in _RESPONSE_FORMATS else "other"
        elif k == "stop" and v is not None:
            out["stop_sha256"] = stable_hash(v)
        elif k == "extra_body" and v:
            out["extra_body_sha256"] = stable_hash(v)
    return out


class Usage(BaseModel):
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None


class CallLink(BaseModel):
    """What an attempt belongs to, so a crash between the call and the node commit stays explainable.

    `dispatch()` fills graph_id / node_id from the RunContext; the caller adds the rest.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    graph_id: str | None = None
    node_id: str | None = None
    node_run_id: str | None = None
    voice_session_id: str | None = None


class CallAttempt(BaseModel):
    """Written by `CallSink.start()` before any egress."""

    model_config = ConfigDict(extra="forbid")

    call_id: str
    """The attempt id. Goes into NodeRun.gateway_call_ids."""
    started_at: datetime
    # links
    graph_id: str | None = None
    node_id: str | None = None
    node_run_id: str | None = None
    voice_session_id: str | None = None
    # Provider identity
    provider_name: str
    provider_kind: ProviderKind | None = None
    """None only for a blocked attempt naming an unknown Provider by a bare name."""
    adapter: str | None = None
    """vllm, external, specialist or rules; None for an unknown Provider."""
    model: str | None = None
    """Effective model id sent to the Provider."""
    revision: str | None = None
    """Effective weights / rule-set revision from the registry."""
    pinned_revision: str | None = None
    """What the ProviderRef asked for (model_version); None when unpinned."""
    prompt_revision: str | None = None
    """Prompt / template revision (e.g. tasks.PROMPT_VERSION)."""
    params: dict[str, Any] = Field(default_factory=dict)
    """Only what `safe_params()` keeps: numeric sampling params, prompt_version, response_format type, response
    schema name and sha256, extra_body / stop sha256. No content."""
    # request
    data_policy: DataPolicy | None = None
    """The policy the guard used; None when refused before it was worked out."""
    input_ids: list[str] = Field(default_factory=list, description="Ids of the contract inputs (no content).")
    attachment_sha256: list[str] = Field(default_factory=list, description="sha256 of attached files (no bytes).")
    attempt: int = 1
    """1 = first try, 2 = the repair attempt."""
    prompt_sha256: str | None = None
    egress: bool = True
    """False for in-process rules and for blocked attempts."""


class CallOutcome(BaseModel):
    """Written by `CallSink.finish()`."""

    model_config = ConfigDict(extra="forbid")

    status: CallStatus
    finished_at: datetime
    latency_ms: float | None = None
    usage: Usage | None = None
    finish_reason: FinishReason | None = None
    """Mapped to a fixed set (normalize_finish_reason)."""
    response_sha256: str | None = None
    error_code: str | None = None
    """Short machine code, e.g. timeout, http_500, policy_refused, validation, abstain_not_allowed."""
    error: str | None = None
    """Safe text: error types, schema locations, HTTP status, ids. Never prompt, reply or Provider text."""
    cost_usd: float | None = None
    """Nullable; no Provider is priced yet."""


class CallRecord(CallAttempt):
    """An attempt and, once finished, its outcome. `status is None` means the outcome is unknown."""

    status: CallStatus | None = None
    finished_at: datetime | None = None
    latency_ms: float | None = None
    usage: Usage | None = None
    finish_reason: FinishReason | None = None
    response_sha256: str | None = None
    error_code: str | None = None
    error: str | None = None
    cost_usd: float | None = None


@runtime_checkable
class CallSink(Protocol):
    """Where attempts are recorded. The backend implements this on Postgres."""

    async def start(self, attempt: CallAttempt) -> None:
        """Persist the attempt. Must not return before it is durable; raising blocks the request."""
        ...

    async def finish(self, call_id: str, outcome: CallOutcome) -> None:
        """Record the outcome of a started attempt. The Gateway calls it once per call_id; a durable sink
        should still make it a conditional update (only while the outcome is unset), so a repeat is harmless."""
        ...


def new_call_id() -> str:
    return f"gc-{uuid.uuid4().hex}"


def now() -> datetime:
    return datetime.now(UTC)


def prompt_hash(messages: list[dict[str, Any]]) -> str:
    return stable_hash(messages)


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _merge(attempt: CallAttempt, outcome: CallOutcome | None) -> CallRecord:
    data = attempt.model_dump()
    if outcome is not None:
        data.update(outcome.model_dump())
    return CallRecord.model_validate(data)


class MemoryCallSink:
    """In-process sink for tests and isolated development."""

    def __init__(self) -> None:
        self._attempts: dict[str, CallAttempt] = {}
        self._outcomes: dict[str, CallOutcome] = {}
        self._lock = threading.Lock()

    async def start(self, attempt: CallAttempt) -> None:
        with self._lock:
            if attempt.call_id in self._attempts:
                raise ValueError(f"attempt {attempt.call_id} already started")
            self._attempts[attempt.call_id] = attempt.model_copy(deep=True)

    async def finish(self, call_id: str, outcome: CallOutcome) -> None:
        with self._lock:
            if call_id not in self._attempts:
                raise ValueError(f"attempt {call_id} was never started")
            if call_id in self._outcomes:
                raise ValueError(f"attempt {call_id} already finished")
            self._outcomes[call_id] = outcome.model_copy(deep=True)

    def read(self) -> list[CallRecord]:
        with self._lock:
            return [_merge(a, self._outcomes.get(cid)) for cid, a in self._attempts.items()]

    def get(self, call_id: str) -> CallRecord | None:
        return next((r for r in self.read() if r.call_id == call_id), None)


class JsonlCallSink:
    """Append-only JSONL file: one `start` line and one `finish` line per attempt.

    Safe for concurrent writers in one process. A `start` line is fsynced before `start()` returns, so it is
    on disk before any request leaves. `read()` merges the lines back into CallRecords.
    """

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def _append(self, event: dict[str, Any], *, sync: bool = False) -> None:
        line = json.dumps(event, ensure_ascii=False) + "\n"
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(line)
                f.flush()
                if sync:
                    os.fsync(f.fileno())

    async def start(self, attempt: CallAttempt) -> None:
        self._append({"event": "start", "attempt": attempt.model_dump(mode="json")}, sync=True)

    async def finish(self, call_id: str, outcome: CallOutcome) -> None:
        self._append({"event": "finish", "call_id": call_id, "outcome": outcome.model_dump(mode="json")})

    def read(self) -> list[CallRecord]:
        if not self.path.exists():
            return []
        attempts: dict[str, CallAttempt] = {}
        outcomes: dict[str, CallOutcome] = {}
        with self.path.open(encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                event = json.loads(line)
                if event.get("event") == "start":
                    a = CallAttempt.model_validate(event["attempt"])
                    attempts[a.call_id] = a
                elif event.get("event") == "finish":
                    outcomes[event["call_id"]] = CallOutcome.model_validate(event["outcome"])
        return [_merge(a, outcomes.get(cid)) for cid, a in attempts.items()]

    def get(self, call_id: str) -> CallRecord | None:
        return next((r for r in self.read() if r.call_id == call_id), None)


async def finish_shielded(sink: CallSink, call_id: str, outcome: CallOutcome) -> None:
    """Run `sink.finish()` to completion even if the caller is cancelled meanwhile, then re-raise that cancellation.

    Raises the finish's own exception when there was no cancellation.
    """
    task = asyncio.ensure_future(sink.finish(call_id, outcome))
    outer: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as e:
            if not (task.done() and task.cancelled()):
                outer = e  # the caller was cancelled; keep waiting for the write
    if outer is not None:
        if not task.cancelled():
            task.exception()  # retrieved; the cancellation wins
        raise outer
    task.result()


class CallScope:
    """One attempt from `start()` to `finish()`: the single finalization path for every call.

    Use as `async with gateway.scope(...) as att:`. Entering appends the call id to the caller's sinks, then
    awaits `sink.start()`. Inside, record the outcome with `att.done(...)`, or `raise att.fail(...)`. Leaving,
    by any route (return, GatewayError, an unexpected exception, cancellation), writes exactly one `finish`,
    shielded from cancellation. An unexpected exception is recorded as `internal_error` and raised as a
    GatewayError; a cancellation is recorded as `cancelled` and re-raised with `gateway_call_ids` on it.
    """

    def __init__(self, sink: CallSink, record: CallAttempt, sinks: Iterable[list[str] | None] = ()) -> None:
        self.sink = sink
        self.record = record
        self.call_id = record.call_id
        self._sinks = [s for s in sinks if s is not None]
        self._outcome: dict[str, Any] | None = None
        self._finished = False
        self._t0: float | None = None
        self._latency: float | None = None

    # timing: from the moment the request is sent until the reply (or failure) arrives
    def sent(self) -> None:
        self._t0, self._latency = time.perf_counter(), None

    def received(self) -> None:
        if self._t0 is not None and self._latency is None:
            self._latency = (time.perf_counter() - self._t0) * 1000

    @property
    def latency(self) -> float | None:
        if self._latency is not None or self._t0 is None:
            return self._latency
        return (time.perf_counter() - self._t0) * 1000

    def done(self, status: CallStatus, *, error: str | None = None, error_code: str | None = None,
             usage: Usage | None = None, finish_reason: FinishReason | None = None,
             response_sha256: str | None = None) -> None:
        """Set the outcome written on exit (the last call wins)."""
        self._outcome = {"status": status, "error": None if error is None else error[:MAX_ERROR_CHARS],
                         "error_code": error_code, "usage": usage, "finish_reason": finish_reason,
                         "response_sha256": response_sha256}

    def fail(self, status: CallStatus, safe: str, code: str, exc: type[GatewayError], detail: str | None = None,
             transient: bool | None = None, **extra: Any) -> GatewayError:
        """Set a failure outcome and return the error to raise (the write happens on exit)."""
        self.done(status, error=safe, error_code=code, **extra)
        return exc(safe, [self.call_id], detail=detail, code=code, transient=transient)

    async def _finish(self, *, swallow: bool = False) -> None:
        if self._finished:
            return
        self._finished = True
        self.received()
        o = self._outcome or {"status": CallStatus.ERROR, "error": "no outcome recorded",
                              "error_code": "internal_error"}
        outcome = CallOutcome(finished_at=now(), latency_ms=self.latency, **o)
        try:
            await finish_shielded(self.sink, self.call_id, outcome)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if swallow:
                return  # the start record shows the outcome as unknown
            raise CallLogError(f"call log finish failed ({type(e).__name__})", [self.call_id], detail=str(e)) from e

    async def __aenter__(self) -> Self:
        for s in self._sinks:  # before start(): the caller keeps the id whatever happens next
            s.append(self.call_id)
        try:
            await self.sink.start(self.record)
        except asyncio.CancelledError as e:
            # start() may have committed before the cancellation landed: finish it (harmless if it didn't).
            self.done(CallStatus.CANCELLED, error="cancelled while recording the start", error_code="cancelled")
            try:
                await self._finish(swallow=True)
            except asyncio.CancelledError:
                pass
            e.gateway_call_ids = [self.call_id]  # type: ignore[attr-defined]
            raise
        except Exception as e:
            self.done(CallStatus.ERROR, error="call log start failed; nothing was sent", error_code="call_log_failed")
            await self._finish(swallow=True)
            raise CallLogError(f"call log start failed ({type(e).__name__}); nothing was sent", [self.call_id],
                               detail=str(e)) from e
        return self

    async def __aexit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: object) -> bool:
        if isinstance(exc, asyncio.CancelledError):
            if self._outcome is None:
                self.done(CallStatus.CANCELLED, error="cancelled while waiting for the provider", error_code="cancelled")
            try:
                await self._finish(swallow=True)
            except asyncio.CancelledError:
                pass  # the original cancellation propagates
            exc.gateway_call_ids = [self.call_id]  # type: ignore[attr-defined]
            return False
        if exc is not None and not isinstance(exc, Exception):  # KeyboardInterrupt, SystemExit
            await self._finish(swallow=True)
            return False
        wrapped: GatewayError | None = None
        if isinstance(exc, GatewayError):
            if self._outcome is None:
                self.done(CallStatus.ERROR, error=str(exc), error_code=exc.code)
            if self.call_id not in exc.call_ids:
                exc.call_ids.append(self.call_id)
        elif exc is not None:  # a bug or an unexpected reply shape: record it, raise a safe error
            safe = f"internal error: {type(exc).__name__}"
            self.done(CallStatus.ERROR, error=safe, error_code="internal_error")
            wrapped = GatewayError(safe, [self.call_id], detail=str(exc), code="internal_error")
        try:
            await self._finish()
        except asyncio.CancelledError as c:
            c.gateway_call_ids = [self.call_id]  # type: ignore[attr-defined]
            raise
        if wrapped is not None:
            raise wrapped from exc
        return False


CallLog = JsonlCallSink
"""Old name of the JSONL sink (the PoC's CallLog)."""
