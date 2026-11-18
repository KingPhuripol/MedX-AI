"""Gateway calls against a fake OpenAI-compatible endpoint: request shape, call log, retry, timeouts."""

import asyncio
import json

import httpx
import pytest
from conftest import OWN, OWN_REV, FakeServer, completion
from medx_contracts.common import DataPolicy, stable_hash

from medx_gateway.calllog import CallAttempt, CallOutcome, CallStatus, JsonlCallSink, new_call_id, now, text_hash
from medx_gateway.errors import GatewayError, GatewayTimeout, InvalidOutputError, ProviderCallError

MSG = [{"role": "user", "content": "Say hello!"}]
OPEN = DataPolicy.EXTERNAL_ALLOWED
SCHEMA = {"type": "object", "properties": {"greeting": {"type": "string"}}, "required": ["greeting"]}


def validate(raw: str):
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        return None, f"not JSON: {e}"
    return (data, None) if isinstance(data, dict) and "greeting" in data else (None, "missing greeting")


def test_request_shape_headers_and_log(make_gateway):
    server = FakeServer(["Hello!"])
    gw = make_gateway(server)
    r = asyncio.run(gw.chat(OWN, MSG, data_policy=OPEN, params={"max_tokens": 32, "prompt_version": "x"}))
    assert r.text == "Hello!"
    [req] = server.requests
    assert req.url.path == "/v1/chat/completions"
    assert req.headers["user-agent"] == "medx-test/1.0"
    assert req.headers["authorization"] == "Bearer sk-test-not-real"
    body = json.loads(req.content)
    assert body["model"] == "own/model" and body["messages"] == MSG
    assert body["temperature"] == 0.0 and body["max_tokens"] == 32
    assert "prompt_version" not in body  # logged, not sent
    assert body["chat_template_kwargs"] == {"enable_thinking": False}

    rec = gw.call_log.get(r.call_id)
    assert rec.status is CallStatus.OK and rec.provider_name == OWN and rec.model == "own/model"
    assert rec.data_policy is OPEN
    assert rec.params["prompt_version"] == "x" and rec.params["max_tokens"] == 32
    assert rec.prompt_sha256 == stable_hash(MSG)
    assert rec.response_sha256 == text_hash("Hello!")
    assert rec.usage.total_tokens == 15 and rec.latency_ms >= 0 and rec.finish_reason == "stop"
    assert rec.revision == OWN_REV and rec.adapter == "vllm" and rec.egress and rec.prompt_revision == "x"
    assert rec.error_code is None and rec.cost_usd is None and rec.finished_at >= rec.started_at


def test_log_never_holds_prompt_or_reply_text(make_gateway):
    """The PoC's MEDX_GATEWAY_LOG_PROMPTS is gone: records hold hashes only."""
    gw = make_gateway(FakeServer(["Hello there, friend!"]))
    asyncio.run(gw.chat(OWN, MSG, data_policy=OPEN))
    text = gw.call_log.path.read_text()
    assert "Say hello!" not in text and "Hello there" not in text and "sk-test-not-real" not in text


def test_call_log_is_append_only_jsonl(tmp_path):
    log = JsonlCallSink(tmp_path / "sub" / "calls.jsonl")
    assert log.read() == []
    ids = []

    async def run():
        for i in range(3):
            a = CallAttempt(call_id=new_call_id(), started_at=now(), provider_name="p", provider_kind="own_model",
                            adapter="vllm", model="m", revision="r", attempt=i + 1)
            await log.start(a)
            ids.append(a.call_id)
        await log.finish(ids[0], CallOutcome(status=CallStatus.OK, finished_at=now()))

    asyncio.run(run())
    lines = [json.loads(x) for x in (tmp_path / "sub" / "calls.jsonl").read_text().splitlines()]
    assert [x["event"] for x in lines] == ["start"] * 3 + ["finish"]
    records = log.read()
    assert [r.call_id for r in records] == ids
    assert records[0].status is CallStatus.OK
    assert records[1].status is None and records[2].status is None  # started, outcome unknown


def test_structured_sends_json_schema_and_validates(make_gateway):
    server = FakeServer(['{"greeting": "hi"}'])
    gw = make_gateway(server)
    res = asyncio.run(gw.structured(OWN, MSG, validate=validate, schema=SCHEMA, schema_name="greet", data_policy=OPEN))
    assert res.value == {"greeting": "hi"} and res.attempts == 1
    rf = server.bodies()[0]["response_format"]
    assert rf == {"type": "json_schema", "json_schema": {"name": "greet", "schema": SCHEMA}}
    rec = gw.call_log.get(res.call_ids[0])
    assert rec.params["response_schema"] == "greet" and rec.params["response_schema_sha256"] == stable_hash(SCHEMA)


def test_one_retry_on_invalid_json(make_gateway):
    server = FakeServer(["not json", '{"greeting": "hi"}'])
    gw = make_gateway(server)
    res = asyncio.run(gw.structured(OWN, MSG, validate=validate, schema=SCHEMA, schema_name="greet", data_policy=OPEN))
    assert res.value == {"greeting": "hi"} and res.attempts == 2
    assert res.usage.total_tokens == 30
    first, second = (gw.call_log.get(c) for c in res.call_ids)
    assert first.status is CallStatus.INVALID_OUTPUT and first.attempt == 1
    assert first.error == "invalid output"  # free-text validator message stays out of the log
    assert second.status is CallStatus.OK and second.attempt == 2
    retry_msgs = server.bodies()[1]["messages"]
    assert retry_msgs[:1] == MSG and retry_msgs[1] == {"role": "assistant", "content": "not json"}
    assert "does not match the required JSON schema" in retry_msgs[2]["content"]


def test_invalid_twice_raises_with_both_call_ids(make_gateway):
    gw = make_gateway(FakeServer(["nope"]))
    with pytest.raises(InvalidOutputError) as err:
        asyncio.run(gw.structured(OWN, MSG, validate=validate, schema=SCHEMA, schema_name="greet", data_policy=OPEN))
    assert len(err.value.call_ids) == 2
    assert [r.status for r in gw.call_log.read()] == [CallStatus.INVALID_OUTPUT] * 2


def test_empty_content_counts_as_invalid(make_gateway):
    gw = make_gateway(FakeServer([httpx.Response(200, json=completion(None)), '{"greeting": "hi"}']))
    res = asyncio.run(gw.structured(OWN, MSG, validate=validate, schema=SCHEMA, schema_name="greet", data_policy=OPEN))
    assert res.attempts == 2


def test_timeout_is_logged_and_not_retried(make_gateway):
    def slow(request):
        raise httpx.ReadTimeout("timed out", request=request)

    server = FakeServer([slow])
    gw = make_gateway(server)
    with pytest.raises(GatewayTimeout) as err:
        asyncio.run(gw.structured(OWN, MSG, validate=validate, schema=SCHEMA, schema_name="greet", data_policy=OPEN))
    assert len(server.requests) == 1  # SDK retries are off; the Executor decides about retrying a node
    [rec] = gw.call_log.read()
    assert err.value.call_ids == [rec.call_id]
    assert rec.status is CallStatus.TIMEOUT and "5.0s" in rec.error


def test_timeout_after_invalid_reply_keeps_all_call_ids(make_gateway):
    def slow(request):
        raise httpx.ReadTimeout("timed out", request=request)

    gw = make_gateway(FakeServer(["nope", slow]))
    with pytest.raises(GatewayTimeout) as err:
        asyncio.run(gw.structured(OWN, MSG, validate=validate, schema=SCHEMA, schema_name="greet", data_policy=OPEN))
    assert [r.call_id for r in gw.call_log.read()] == err.value.call_ids
    assert len(err.value.call_ids) == 2


def test_http_error_is_logged(make_gateway):
    gw = make_gateway(FakeServer([httpx.Response(500, json={"error": {"message": "boom"}})]))
    with pytest.raises(ProviderCallError, match="HTTP 500"):
        asyncio.run(gw.chat(OWN, MSG, data_policy=OPEN))
    [rec] = gw.call_log.read()
    assert rec.status is CallStatus.ERROR and rec.latency_ms is not None


def test_connection_error_is_logged(make_gateway):
    def down(request):
        raise httpx.ConnectError("refused", request=request)

    gw = make_gateway(FakeServer([down]))
    with pytest.raises(ProviderCallError, match="APIConnectionError"):
        asyncio.run(gw.chat(OWN, MSG, data_policy=OPEN))
    assert gw.call_log.read()[0].status is CallStatus.ERROR


def test_rules_provider_is_not_called_over_http(make_gateway):
    server = FakeServer(["x"])
    gw = make_gateway(server)
    with pytest.raises(GatewayError, match="runs in-process"):
        asyncio.run(gw.chat("rules:redflag", MSG, data_policy=OPEN))
    assert server.requests == []
