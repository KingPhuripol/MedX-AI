"""Regression tests for the Codex review of 17 Nov 2026 (findings 1-5)."""

import asyncio
import json

import httpx
import openai
import pytest
from conftest import OWN, FakeServer, completion, registry
from medx_contracts.common import DataPolicy
from medx_contracts.examples import demo_t1_outputs

from medx_gateway.calllog import CallStatus, JsonlCallSink
from medx_gateway.errors import InvalidOutputError, MalformedResponseError, ProviderCallError
from medx_gateway.gateway import Gateway
from medx_gateway.tasks import run_node, run_t1_department, t1_department_context, t1_department_inputs

MSG = [{"role": "user", "content": "Say hello!"}]
OPEN = DataPolicy.EXTERNAL_ALLOWED
SCHEMA = {"type": "object"}
GOOD = {"status": "ok", "summary": "Dyspnea and fever; SpO2 91%.", "department": "emergency",
        "rationale": "Hypoxia with a Red-flag alert.", "cites": ["o-t1-text", "o-t1-vitals", "o-t1-alerts"]}
MARKER = "PATIENT-TEXT-MARKER"


def ok_validate(raw):
    return json.loads(raw), None


# ---------------------------------------------------------------- 1. outputs never weaker than the guard's policy


def test_input_without_policy_makes_local_only_outputs(make_gateway):
    inputs = t1_department_inputs()
    inputs[0] = inputs[0].model_copy(update={"data_policy": None})  # upstream lost its policy
    gw = make_gateway(FakeServer([json.dumps(GOOD)]))
    r = asyncio.run(run_node(gw, OWN, t1_department_context("o-x"), inputs))
    assert r.problems == [] and r.outputs
    assert all(o.data_policy is DataPolicy.LOCAL_ONLY for o in r.outputs)
    assert gw.call_log.read()[0].data_policy is DataPolicy.LOCAL_ONLY


def test_rule_abstention_is_never_weaker_than_inputs(make_gateway):
    server = FakeServer([json.dumps(GOOD)])
    inputs = [demo_t1_outputs()["read_text"].model_copy(update={"data_policy": None})]  # no Vitals -> abstain
    r = asyncio.run(run_node(make_gateway(server), OWN, t1_department_context("o-x"), inputs))
    assert r.abstained_by_rule and server.requests == []
    assert r.outputs[0].data_policy is DataPolicy.LOCAL_ONLY


def test_structured_result_reports_the_guard_policy(make_gateway):
    gw = make_gateway(FakeServer(['{"a": 1}']))
    res = asyncio.run(gw.structured(OWN, MSG, validate=ok_validate, schema=SCHEMA, schema_name="x"))
    assert res.data_policy is DataPolicy.LOCAL_ONLY  # no inputs, nothing declared: fail safe


# ---------------------------------------------------------------- 2. redirects are not followed


def test_redirect_is_refused_and_logged(tmp_path):
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        if request.url.host == "fake.test":
            return httpx.Response(307, headers={"location": "http://elsewhere.test/v1/chat/completions"})
        return httpx.Response(200, json=completion("leaked"))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)
    gw = Gateway(registry(), JsonlCallSink(tmp_path / "calls.jsonl"), http_client=client)
    with pytest.raises(ProviderCallError, match="HTTP 307 \\(redirect refused\\)") as err:
        asyncio.run(gw.chat(OWN, MSG, data_policy=OPEN))
    assert seen == ["fake.test"]
    [rec] = gw.call_log.read()
    assert rec.status is CallStatus.ERROR and err.value.call_ids == [rec.call_id]


def test_default_client_does_not_follow_redirects(tmp_path):
    gw = Gateway(registry(), JsonlCallSink(tmp_path / "calls.jsonl"))
    sdk = gw._client(gw.registry.get(OWN))
    assert isinstance(sdk, openai.AsyncOpenAI) and sdk._client.follow_redirects is False


# ---------------------------------------------------------------- 3. no content in the log unless log_prompts


def test_provider_error_body_stays_out_of_the_log(make_gateway):
    body = {"error": {"message": f"bad request near '{MARKER}'"}}
    gw = make_gateway(FakeServer([httpx.Response(400, json=body)]))
    with pytest.raises(ProviderCallError) as err:
        asyncio.run(gw.chat(OWN, MSG, data_policy=OPEN))
    assert MARKER not in str(err.value) and MARKER in err.value.detail
    assert err.value.code == "http_400" and not err.value.transient
    rec = gw.call_log.read()[-1]
    assert rec.error == "HTTP 400" and rec.error_code == "http_400"
    assert MARKER not in gw.call_log.path.read_text()


def test_validation_errors_log_types_not_values(make_gateway):
    wrong_type = {**GOOD, "summary": [MARKER]}
    unknown_cite = {**GOOD, "cites": [f"it-{MARKER}"]}
    gw = make_gateway(FakeServer([json.dumps(wrong_type), json.dumps(unknown_cite)]))
    with pytest.raises(InvalidOutputError) as err:
        asyncio.run(run_t1_department(gw, OWN))
    first, second = gw.call_log.read()
    assert first.error.startswith("validation: ") and "string_type@" in first.error
    assert second.error == "check_output: unknown_cites"
    log_text = gw.call_log.path.read_text()
    assert MARKER not in log_text and MARKER not in str(err.value)
    assert MARKER in err.value.detail  # still available in-process for debugging


def test_validation_detail_reaches_the_repair_prompt_not_the_log(make_gateway):
    """The PoC logged the detail with log_prompts on; that flag is gone. The model still sees it on repair."""
    server = FakeServer([json.dumps({**GOOD, "summary": [MARKER]}), json.dumps(GOOD)])
    gw = make_gateway(server)
    asyncio.run(run_t1_department(gw, OWN))
    assert MARKER not in gw.call_log.path.read_text()
    assert MARKER in server.bodies()[1]["messages"][-1]["content"]


# ---------------------------------------------------------------- 4. cancellation keeps its records


async def _hang(request):
    await asyncio.sleep(3600)


def test_cancelled_call_is_logged_and_ids_recoverable(make_gateway):
    gw = make_gateway(FakeServer(["not json", _hang]))
    sink: list[str] = []

    async def run():
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(gw.structured(OWN, MSG, validate=lambda raw: (None, "bad"), schema=SCHEMA,
                                                 schema_name="x", data_policy=OPEN, call_id_sink=sink), 0.5)

    asyncio.run(run())
    records = gw.call_log.read()
    assert [r.status for r in records] == [CallStatus.INVALID_OUTPUT, CallStatus.CANCELLED]
    assert sink == [r.call_id for r in records]


def test_cancelled_error_carries_call_ids(make_gateway):
    gw = make_gateway(FakeServer(["not json", _hang]))

    async def run():
        task = asyncio.create_task(gw.structured(OWN, MSG, validate=lambda raw: (None, "bad"), schema=SCHEMA,
                                                 schema_name="x", data_policy=OPEN))
        await asyncio.sleep(0.2)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError as e:
            return e

    err = asyncio.run(run())
    assert isinstance(err, asyncio.CancelledError)
    assert err.gateway_call_ids == [r.call_id for r in gw.call_log.read()]
    assert len(err.gateway_call_ids) == 2


def test_run_node_passes_the_sink(make_gateway):
    gw = make_gateway(FakeServer([_hang]))
    sink: list[str] = []

    async def run():
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(run_t1_department_with_sink(gw, sink), 0.3)

    asyncio.run(run())
    assert sink == [r.call_id for r in gw.call_log.read()] and len(sink) == 1


async def run_t1_department_with_sink(gw, sink):
    return await run_node(gw, OWN, t1_department_context("o-x"), t1_department_inputs(), call_id_sink=sink)


# ---------------------------------------------------------------- 5. malformed 200s and failing validators


def _malformed(message_null: bool) -> httpx.Response:
    body = completion("x")
    if message_null:
        body["choices"][0]["message"] = None
    else:
        body["choices"] = []
    return httpx.Response(200, json=body)


@pytest.mark.parametrize("message_null", [True, False])
def test_malformed_200_is_logged_and_raised(make_gateway, message_null):
    gw = make_gateway(FakeServer(["not json", _malformed(message_null)]))
    with pytest.raises(MalformedResponseError, match="malformed response") as err:
        asyncio.run(gw.structured(OWN, MSG, validate=lambda raw: (None, "bad"), schema=SCHEMA, schema_name="x",
                                  data_policy=OPEN))
    records = gw.call_log.read()
    assert [r.status for r in records] == [CallStatus.INVALID_OUTPUT, CallStatus.INVALID_OUTPUT]
    assert err.value.call_ids == [r.call_id for r in records]


def test_validator_that_raises_is_logged_and_wrapped(make_gateway):
    calls = {"n": 0}

    def flaky(raw):
        calls["n"] += 1
        if calls["n"] == 1:
            return None, "bad"
        raise RuntimeError(MARKER)

    gw = make_gateway(FakeServer(["first", "second"]))
    with pytest.raises(InvalidOutputError, match="validator raised RuntimeError") as err:
        asyncio.run(gw.structured(OWN, MSG, validate=flaky, schema=SCHEMA, schema_name="x", data_policy=OPEN))
    records = gw.call_log.read()
    assert [r.status for r in records] == [CallStatus.INVALID_OUTPUT, CallStatus.INVALID_OUTPUT]
    assert err.value.call_ids == [r.call_id for r in records]
    assert MARKER not in gw.call_log.path.read_text()


# ---------------------------------------------------------------- re-check, 17 Nov 2026


def test_extra_key_name_is_not_logged(make_gateway):
    """Re-check 1: an invented property name is model text; the log shows <extra> instead."""
    key = "SYNTHETIC-PRIVATE-FIELD-NAME"
    gw = make_gateway(FakeServer([json.dumps({**GOOD, key: 1})]))
    with pytest.raises(InvalidOutputError) as err:
        asyncio.run(run_t1_department(gw, OWN))
    first = gw.call_log.read()[0]
    assert first.error == "validation: extra_forbidden@ok.<extra>"
    assert key not in gw.call_log.path.read_text() and key not in str(err.value)
    assert key in err.value.detail


def test_known_schema_names_and_indexes_are_kept(make_gateway):
    gw = make_gateway(FakeServer([json.dumps({**GOOD, "key_points": ["fine", 7]})]))
    with pytest.raises(InvalidOutputError):
        asyncio.run(run_t1_department(gw, OWN))
    assert gw.call_log.read()[0].error == "validation: string_type@ok.key_points.1"


def test_generic_validation_summary_hides_unknown_names():
    from pydantic import BaseModel, ConfigDict, ValidationError

    from medx_gateway.gateway import Problem

    class M(BaseModel):
        model_config = ConfigDict(extra="forbid")
        a: int

    with pytest.raises(ValidationError) as e:
        M.model_validate({"a": "x", MARKER: 1})
    summary = Problem.from_validation_error(e.value).summary  # no known names: every name is hidden
    assert MARKER not in summary and summary == "validation: int_parsing@<extra>; extra_forbidden@<extra>"


def test_broken_json_body_is_logged_with_all_ids(make_gateway):
    """Re-check 2: the SDK's own JSON decoding fails on a 200 with a broken body."""
    broken = httpx.Response(200, content=b"{broken", headers={"content-type": "application/json"})
    gw = make_gateway(FakeServer(["not json", broken]))
    with pytest.raises(MalformedResponseError, match="malformed response") as err:
        asyncio.run(gw.structured(OWN, MSG, validate=lambda raw: (None, "bad"), schema=SCHEMA, schema_name="x",
                                  data_policy=OPEN))
    records = gw.call_log.read()
    assert [r.status for r in records] == [CallStatus.INVALID_OUTPUT, CallStatus.INVALID_OUTPUT]
    assert err.value.call_ids == [r.call_id for r in records]
    assert records[1].error == "malformed response: JSONDecodeError"


def test_shared_sink_does_not_mix_concurrent_calls(make_gateway):
    """Re-check 3: A starts, B finishes, A finishes; each reports only its own id."""

    async def reply(request):
        if b"slow" in request.content:
            await asyncio.sleep(0.2)
        return httpx.Response(200, json=completion('{"a": 1}'))

    gw = make_gateway(FakeServer([reply]))
    sink: list[str] = []

    async def run():
        a = asyncio.create_task(gw.structured(OWN, [{"role": "user", "content": "slow"}], validate=ok_validate,
                                              schema=SCHEMA, schema_name="x", data_policy=OPEN, call_id_sink=sink))
        await asyncio.sleep(0.05)
        b = await gw.structured(OWN, MSG, validate=ok_validate, schema=SCHEMA, schema_name="x", data_policy=OPEN,
                                call_id_sink=sink)
        return await a, b

    a, b = asyncio.run(run())
    assert a.attempts == 1 and b.attempts == 1 and a.call_ids != b.call_ids
    assert sink == [*a.call_ids, *b.call_ids]  # ids go into the sink when each attempt starts
