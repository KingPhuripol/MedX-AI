"""Model-call log (Sem1 R70): one JSONL record per model call, success or failure.

Stores hashes of the prompt and response, not the text, unless `log_prompts` is on
(local debugging only). The long-term home is a Postgres table (stack.md); the record
shape is meant to move there unchanged.
"""

from __future__ import annotations

import hashlib
import threading
import uuid
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from medx_contracts.common import DataPolicy, stable_hash
from medx_contracts.nodes import ProviderKind
from pydantic import BaseModel, ConfigDict, Field


class CallStatus(StrEnum):
    OK = "ok"
    INVALID_OUTPUT = "invalid_output"
    """The model answered, but the reply failed schema validation."""
    TIMEOUT = "timeout"
    ERROR = "error"
    """HTTP or connection error."""
    REFUSED = "refused"
    """Blocked by the data-policy guard; nothing was sent."""
    CANCELLED = "cancelled"
    """The awaiting task was cancelled (e.g. an Executor timeout) before the call finished."""


class Usage(BaseModel):
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None


class CallRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    call_id: str
    time: datetime
    provider_name: str
    provider_kind: ProviderKind
    model: str | None
    params: dict[str, Any] = Field(default_factory=dict)
    data_policy: DataPolicy | None
    input_ids: list[str] = Field(default_factory=list, description="Ids of the contract inputs (no content).")
    attempt: int = 1
    prompt_sha256: str
    response_sha256: str | None = None
    latency_ms: float | None = None
    usage: Usage | None = None
    finish_reason: str | None = None
    status: CallStatus
    error: str | None = None
    """Without log_prompts: error types, locations and HTTP status only, never prompt/reply/provider text."""
    prompt_text: list[dict[str, Any]] | None = None
    response_text: str | None = None


def new_call_id() -> str:
    return f"gc-{uuid.uuid4().hex}"


def now() -> datetime:
    return datetime.now(UTC)


def prompt_hash(messages: list[dict[str, Any]]) -> str:
    return stable_hash(messages)


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class CallLog:
    """Append-only JSONL file. Safe for concurrent writers in one process."""

    def __init__(self, path: Path | str, *, log_prompts: bool = False) -> None:
        self.path = Path(path)
        self.log_prompts = log_prompts
        self._lock = threading.Lock()

    def append(self, record: CallRecord) -> str:
        if not self.log_prompts:
            record = record.model_copy(update={"prompt_text": None, "response_text": None})
        line = record.model_dump_json(exclude_none=False) + "\n"
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(line)
        return record.call_id

    def read(self) -> list[CallRecord]:
        if not self.path.exists():
            return []
        with self.path.open(encoding="utf-8") as f:
            return [CallRecord.model_validate_json(line) for line in f if line.strip()]

    def get(self, call_id: str) -> CallRecord | None:
        return next((r for r in self.read() if r.call_id == call_id), None)
