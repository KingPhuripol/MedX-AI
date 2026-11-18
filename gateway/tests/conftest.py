"""Shared fakes: an OpenAI-compatible chat endpoint and a specialist endpoint served by httpx.MockTransport
(no network), a registry with one Provider per adapter, and an in-memory file resolver."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from medx_contracts.common import FileRef, ImageFormat, Source, SourceKind
from medx_contracts.data import CXRImage
from medx_contracts.nodes import ProviderKind

from medx_gateway.calllog import JsonlCallSink
from medx_gateway.gateway import Gateway
from medx_gateway.registry import (
    EXTERNAL_TEXT_TASKS,
    LLM_TEXT_TASKS,
    NO_THINKING,
    Modality,
    ProviderConfig,
    ProviderRegistry,
    tasks,
)

OWN = "own-test"
EXTERNAL = "external-test"
SPECIALIST = "specialist-test"
OWN_REV = "own-rev-1"
EXT_REV = "ext-rev-1"
SPEC_REV = "spec-rev-1"
ALLOWLIST = ["http://fake.test/v1"]
SPECIALIST_URL = "http://specialist.test/v1/read"
LOCAL_ONLY_ALLOWLIST = ["http://fake.test/v1", "http://specialist.test/v1"]
"""The fake team endpoints (own model and specialist) may receive local_only data."""

PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic-png-bytes"
JPEG = b"\xff\xd8\xff" + b"synthetic-jpeg-bytes"


def completion(content: str | None, *, prompt_tokens: int = 10, completion_tokens: int = 5) -> dict:
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 0,
        "model": "test-model",
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                  "total_tokens": prompt_tokens + completion_tokens},
    }


class FakeServer:
    """Replies from a list (one per request, last one repeats). Records every request."""

    def __init__(self, replies: list[str | Callable[[httpx.Request], httpx.Response] | httpx.Response]) -> None:
        self.replies = replies
        self.requests: list[httpx.Request] = []

    def bodies(self) -> list[dict]:
        return [json.loads(r.content) for r in self.requests]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        reply = self.replies[min(len(self.requests), len(self.replies)) - 1]
        if callable(reply):
            return reply(request)
        if isinstance(reply, httpx.Response):
            return reply
        return httpx.Response(200, json=completion(reply))


def registry() -> ProviderRegistry:
    common = {"base_url": "http://fake.test/v1", "api_key": "sk-test-not-real", "params": {"temperature": 0.0},
              "headers": {"User-Agent": "medx-test/1.0"}, "timeout_s": 5.0}
    return ProviderRegistry([
        ProviderConfig(name=OWN, kind=ProviderKind.OWN_MODEL, model="own/model", revision=OWN_REV,
                       tasks=LLM_TEXT_TASKS, extra_body=NO_THINKING, **common),
        ProviderConfig(name=EXTERNAL, kind=ProviderKind.EXTERNAL_MODEL, model="ext/model", revision=EXT_REV,
                       tasks=EXTERNAL_TEXT_TASKS | tasks("reader_cxr"),
                       modalities=frozenset({Modality.TEXT, Modality.IMAGE_2D}), **common),
        ProviderConfig(name=SPECIALIST, kind=ProviderKind.SPECIALIST_MODEL, model="cxr-classifier",
                       revision=SPEC_REV, tasks=tasks("reader_cxr"), modalities=frozenset({Modality.IMAGE_2D}),
                       base_url=SPECIALIST_URL, api_key="sk-test-not-real", timeout_s=5.0),
        ProviderConfig(name="rules:redflag", kind=ProviderKind.RULES, revision="redflag-0", tasks=tasks("red_flag")),
    ], external_allowlist=ALLOWLIST, local_only_allowlist=LOCAL_ONLY_ALLOWLIST)


def client(server) -> httpx.AsyncClient:
    """The injected client the Gateway accepts: no redirects, no env proxies."""
    return httpx.AsyncClient(transport=httpx.MockTransport(server), trust_env=False)


class MemoryFiles:
    """FileResolver over a dict {(patient_id, uri): bytes}. Records every read."""

    def __init__(self, files: dict[tuple[str, str], bytes] | None = None) -> None:
        self.files = dict(files or {})
        self.reads: list[tuple[str, str]] = []

    async def read(self, patient_id: str, file: FileRef, *, max_bytes: int) -> bytes:
        self.reads.append((patient_id, file.uri))
        try:
            return self.files[(patient_id, file.uri)][: max_bytes + 1]
        except KeyError:
            raise PermissionError(f"no file {file.uri} for patient {patient_id}") from None


def cxr(data: bytes = PNG, *, item_id: str = "it-cxr", patient_id: str = "p-demo-001",
        fmt: ImageFormat = ImageFormat.PNG, source: SourceKind = SourceKind.SYNTHETIC, **ref) -> CXRImage:
    uri = f"s3://medx-dev/{patient_id}/{item_id}.{fmt.value}"
    file = FileRef(uri=uri, sha256=hashlib.sha256(data).hexdigest(), **ref)
    return CXRImage(item_id=item_id, patient_id=patient_id, available_at=datetime(2026, 11, 1, tzinfo=UTC),
                    source=Source(kind=source), file=file, format=fmt)


@pytest.fixture
def make_gateway(tmp_path: Path):
    def make(server: FakeServer, **kw) -> Gateway:
        return Gateway(registry(), JsonlCallSink(tmp_path / "calls.jsonl"), http_client=client(server), **kw)

    return make
