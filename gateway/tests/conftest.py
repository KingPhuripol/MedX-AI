"""Shared fakes: an OpenAI-compatible chat endpoint served by httpx.MockTransport (no network)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from medx_contracts.nodes import ProviderKind

from medx_gateway.calllog import CallLog
from medx_gateway.gateway import Gateway
from medx_gateway.registry import NO_THINKING, ProviderConfig, ProviderRegistry

OWN = "own-test"
EXTERNAL = "external-test"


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
        ProviderConfig(name=OWN, kind=ProviderKind.OWN_MODEL, model="own/model", extra_body=NO_THINKING, **common),
        ProviderConfig(name=EXTERNAL, kind=ProviderKind.EXTERNAL_MODEL, model="ext/model", **common),
        ProviderConfig(name="rules:redflag", kind=ProviderKind.RULES),
    ])


@pytest.fixture
def make_gateway(tmp_path: Path):
    def make(server: FakeServer, *, log_prompts: bool = False) -> Gateway:
        client = httpx.AsyncClient(transport=httpx.MockTransport(server))
        return Gateway(registry(), CallLog(tmp_path / "calls.jsonl", log_prompts=log_prompts), http_client=client)

    return make
