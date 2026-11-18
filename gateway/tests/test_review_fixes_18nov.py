"""Regression tests for the Codex review of 18 Nov 2026 (findings 1-10).

Every refusal asserts zero outbound requests.
"""

import asyncio
import hashlib
import json
from dataclasses import replace

import httpx
import openai
import pytest
from conftest import (
    OWN,
    OWN_REV,
    PNG,
    SPECIALIST,
    SPECIALIST_URL,
    FakeServer,
    MemoryFiles,
    client,
    completion,
    cxr,
    registry,
)
from medx_contracts.common import DataPolicy, SourceKind
from medx_contracts.graph import ProviderRef
from medx_contracts.model_io import RunContext
from medx_contracts.nodes import NodeKind, ProviderKind

from medx_gateway.calllog import CallStatus, FinishReason, JsonlCallSink, MemoryCallSink, safe_params
from medx_gateway.config import GatewaySettings
from medx_gateway.errors import (
    CallLogError,
    FileUnavailableError,
    GatewayError,
    InputRefusedError,
    InvalidOutputError,
    MalformedResponseError,
    PolicyError,
    ProviderCallError,
    RevisionMismatchError,
    UnknownProviderError,
)
from medx_gateway.files import Attachment, FileRefused, FileStorageUnavailable
from medx_gateway.gateway import Gateway
from medx_gateway.node_io import PROMPT_VERSION
from medx_gateway.registry import ProviderConfig, ProviderRegistry, base_url_allowed, build_registry, tasks
from medx_gateway.tasks import run_node, t1_department_context, t1_department_inputs

MSG = [{"role": "user", "content": "Say hello!"}]
OPEN = DataPolicy.EXTERNAL_ALLOWED
LOCAL = DataPolicy.LOCAL_ONLY
SCHEMA = {"type": "object"}
MARKER = "PATIENT-TEXT-MARKER"
GOOD = {"status": "ok", "summary": "Dyspnea and fever; SpO2 91%.", "department": "emergency",
        "rationale": "Hypoxia with a Red-flag alert.", "cites": ["o-t1-text", "o-t1-vitals", "o-t1-alerts"]}
SPEC_REPLY = {"status": "ok", "summary": "No acute findings.",
              "findings": [{"label": "pleural effusion", "status": "absent", "evidence": ["it-cxr"]}],
              "cites": ["it-cxr"]}
CXR_CTX = RunContext(graph_id="g-t2", node_id="read_cxr", kind=NodeKind.READER_CXR,
                     produced_at=t1_department_context("x").produced_at, id_prefix="o-cxr")


def ok_validate(raw):
    return json.loads(raw), None


def blocked(records, code: str):
    [rec] = records
    assert rec.status is CallStatus.REFUSED and rec.egress is False and rec.error_code == code
    return rec


def gateway_with(server: FakeServer, tmp_path, *, local_only_allowlist=(), **kw) -> Gateway:
    reg = registry()
    reg.local_only_allowlist = tuple(local_only_allowlist)
    return Gateway(reg, JsonlCallSink(tmp_path / "calls.jsonl"), http_client=client(server), **kw)


def t1_local_only() -> list:
    return [x.model_copy(update={"data_policy": LOCAL}) for x in t1_department_inputs()]


# ---------------------------------------------------------------- 1. destination trust for local_only


def test_local_only_to_an_own_model_off_the_allowlist_is_refused(tmp_path):
    server = FakeServer([json.dumps(GOOD)])
    gw = gateway_with(server, tmp_path, local_only_allowlist=["http://specialist.test/v1"])
    with pytest.raises(PolicyError, match="local-only allowlist") as err:
        asyncio.run(run_node(gw, OWN, t1_department_context("o-x"), t1_local_only()))
    assert server.requests == [] and not err.value.transient
    rec = blocked(gw.call_log.read(), "local_only_not_allowlisted")
    assert err.value.call_ids == [rec.call_id]


def test_empty_local_only_allowlist_fails_closed(tmp_path):
    server = FakeServer(["hi"])
    gw = gateway_with(server, tmp_path, local_only_allowlist=())
    with pytest.raises(PolicyError):
        asyncio.run(gw.chat(OWN, MSG))  # no inputs, nothing declared: local_only (fail safe)
    assert server.requests == []
    blocked(gw.call_log.read(), "local_only_not_allowlisted")


def test_local_only_image_to_a_specialist_off_the_allowlist_is_refused_before_reading(tmp_path):
    server = FakeServer([httpx.Response(200, json=SPEC_REPLY)])
    item = cxr(source=SourceKind.MIMIC_CXR)
    files = MemoryFiles({(item.patient_id, item.file.uri): PNG})
    gw = gateway_with(server, tmp_path, local_only_allowlist=["http://fake.test/v1"], file_resolver=files)
    with pytest.raises(PolicyError):
        asyncio.run(run_node(gw, SPECIALIST, CXR_CTX, [item]))
    assert server.requests == [] and files.reads == []
    blocked(gw.call_log.read(), "local_only_not_allowlisted")


def test_external_allowed_data_still_reaches_a_provider_off_the_list(tmp_path):
    server = FakeServer([json.dumps(GOOD)])
    gw = gateway_with(server, tmp_path, local_only_allowlist=())
    r = asyncio.run(run_node(gw, OWN, t1_department_context("o-x"), t1_department_inputs()))
    assert len(server.requests) == 1 and r.data_policy is OPEN


def test_rules_providers_are_exempt(tmp_path):
    from test_adapters import RF_CTX, rf_inputs, spo2_rule

    server = FakeServer(["x"])
    gw = gateway_with(server, tmp_path, local_only_allowlist=())  # no network Provider may get local_only
    gw.register_rule("rules:spo2", spo2_rule, revision="test-1", tasks_=["red_flag"])
    inputs = [x.model_copy(update={"data_policy": LOCAL}) for x in rf_inputs()]
    r = asyncio.run(run_node(gw, "rules:spo2", RF_CTX, inputs))
    assert r.data_policy is LOCAL and server.requests == []
    [rec] = gw.call_log.read()
    assert rec.status is CallStatus.OK and rec.egress is False


def test_local_only_allowlist_setting(monkeypatch):
    monkeypatch.setenv("MEDX_GATEWAY_LOCAL_ONLY_ALLOWLIST", "http://a.test/v1, http://b.test")
    s = GatewaySettings(_env_file=None)
    assert s.local_only_allowlist == ["http://a.test/v1", "http://b.test"]
    assert build_registry(s).local_only_allowlist == ("http://a.test/v1", "http://b.test")
    monkeypatch.delenv("MEDX_GATEWAY_LOCAL_ONLY_ALLOWLIST")
    assert build_registry(GatewaySettings(_env_file=None)).local_only_allowlist == ()


# ---------------------------------------------------------------- 2. attachments and raw image parts


def _external_cxr_call(gw, item, attachment, messages=MSG):
    return gw.chat("external-test", messages, inputs=[item], attachments=[attachment])


@pytest.mark.parametrize("case", ["other_bytes", "forged_sha", "too_large", "bad_magic", "bad_mime", "not_input"])
def test_bad_attachments_are_refused_on_chat(tmp_path, case):
    server = FakeServer(["hi"])
    gw = gateway_with(server, tmp_path, max_image_bytes=1024)
    item = cxr()
    good = Attachment(item_id=item.item_id, content_type="image/png", sha256=item.file.sha256, data=PNG)
    other = b"\x89PNG\r\n\x1a\n" + b"another-patients-image"
    att, code = {
        "other_bytes": (replace(good, data=other), "image_hash_mismatch"),
        "forged_sha": (replace(good, data=other, sha256=hashlib.sha256(other).hexdigest()), "image_hash_mismatch"),
        "too_large": (replace(good, data=PNG + b"x" * 2048), "image_too_large"),
        "bad_magic": (None, "image_format"),
        "bad_mime": (replace(good, content_type="image/gif"), "image_format"),
        "not_input": (replace(good, item_id="it-other"), "attachment_not_input"),
    }[case]
    if case == "bad_magic":
        junk = b"GIF89a-not-a-png"
        item = cxr(junk)
        att = Attachment(item_id=item.item_id, content_type="image/png", sha256=item.file.sha256, data=junk)
    with pytest.raises(InputRefusedError) as err:
        asyncio.run(_external_cxr_call(gw, item, att))
    assert server.requests == [] and err.value.code == code
    blocked(gw.call_log.read(), code)


def test_valid_attachment_goes_out_once(tmp_path):
    server = FakeServer(["hi"])
    gw = gateway_with(server, tmp_path)
    item = cxr()
    att = Attachment(item_id=item.item_id, content_type="image/png", sha256=item.file.sha256, data=PNG)
    asyncio.run(_external_cxr_call(gw, item, att))
    [body] = server.bodies()
    assert [p["type"] for p in body["messages"][-1]["content"]] == ["text", "image_url"]


def test_raw_image_parts_from_callers_are_refused(tmp_path):
    server = FakeServer(["hi"])
    gw = gateway_with(server, tmp_path)
    raw = [{"role": "user", "content": [{"type": "text", "text": "look"},
                                        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]}]
    with pytest.raises(InputRefusedError):
        asyncio.run(gw.chat("external-test", raw, data_policy=OPEN))
    assert server.requests == []
    blocked(gw.call_log.read(), "raw_content_part_refused")


def test_require_pinned_applies_to_bare_names_on_chat_and_structured(tmp_path):
    server = FakeServer(['{"a": 1}'])
    gw = gateway_with(server, tmp_path, local_only_allowlist=["http://fake.test/v1"], require_pinned=True)
    with pytest.raises(RevisionMismatchError, match="not pinned"):
        asyncio.run(gw.chat(OWN, MSG, data_policy=OPEN))
    with pytest.raises(RevisionMismatchError, match="not pinned"):
        asyncio.run(gw.structured(OWN, MSG, validate=ok_validate, schema=SCHEMA, schema_name="x", data_policy=OPEN))
    assert server.requests == []
    assert [r.error_code for r in gw.call_log.read()] == ["revision_unpinned", "revision_unpinned"]
    pinned = ProviderRef(kind=ProviderKind.OWN_MODEL, name=OWN, model_version=OWN_REV)
    asyncio.run(gw.chat(pinned, MSG, data_policy=OPEN))
    assert len(server.requests) == 1


# ---------------------------------------------------------------- 3. cancellation and finalization


class SlowStartSink(MemoryCallSink):
    """start() commits, then the await is still pending when the caller is cancelled."""

    async def start(self, attempt):
        await super().start(attempt)
        await asyncio.sleep(3600)


class SlowFinishSink(MemoryCallSink):
    def __init__(self) -> None:
        super().__init__()
        self.finishes = 0

    async def finish(self, call_id, outcome):
        self.finishes += 1
        await asyncio.sleep(0.2)
        await super().finish(call_id, outcome)


def test_cancel_after_start_commits_still_finishes_the_record():
    server = FakeServer(["hi"])
    sink = SlowStartSink()
    gw = Gateway(registry(), sink, http_client=client(server))
    ids: list[str] = []

    async def run():
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(gw.chat(OWN, MSG, data_policy=OPEN, call_id_sink=ids), 0.1)

    asyncio.run(run())
    [rec] = sink.read()
    assert server.requests == [] and ids == [rec.call_id]
    assert rec.status is CallStatus.CANCELLED and rec.error_code == "cancelled"


def test_cancel_during_finish_lets_the_finish_complete_once():
    server = FakeServer(["hi"])
    sink = SlowFinishSink()
    gw = Gateway(registry(), sink, http_client=client(server))
    ids: list[str] = []

    async def run():
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(gw.chat(OWN, MSG, data_policy=OPEN, call_id_sink=ids), 0.1)

    asyncio.run(run())
    [rec] = sink.read()
    assert ids == [rec.call_id] and rec.status is CallStatus.OK and sink.finishes == 1


def test_call_id_reaches_the_sink_even_when_start_fails():
    class FailStart(MemoryCallSink):
        async def start(self, attempt):
            raise ConnectionError("db down")

    server = FakeServer(["hi"])
    gw = Gateway(registry(), FailStart(), http_client=client(server))
    ids: list[str] = []
    with pytest.raises(CallLogError) as err:
        asyncio.run(gw.chat(OWN, MSG, data_policy=OPEN, call_id_sink=ids))
    assert server.requests == [] and len(ids) == 1 and err.value.call_ids == ids


@pytest.mark.parametrize("content", [{"text": MARKER}, [{"type": "text", "text": MARKER}], 7])
def test_non_text_content_is_a_recorded_malformed_reply(make_gateway, content):
    gw = make_gateway(FakeServer([httpx.Response(200, json=completion(content))]))
    with pytest.raises(MalformedResponseError, match="content is not text") as err:
        asyncio.run(gw.chat(OWN, MSG, data_policy=OPEN))
    [rec] = gw.call_log.read()
    assert rec.status is CallStatus.INVALID_OUTPUT and rec.error_code == "malformed_response"
    assert err.value.call_ids == [rec.call_id] and MARKER not in gw.call_log.path.read_text()


def test_unexpected_error_inside_an_attempt_is_finished_and_wrapped(make_gateway, monkeypatch):
    import medx_gateway.gateway as gateway_module

    def broken(text):
        raise AttributeError(MARKER)

    monkeypatch.setattr(gateway_module, "text_hash", broken)  # fails outside every specific handler
    gw = make_gateway(FakeServer(["hi"]))
    ids: list[str] = []
    with pytest.raises(GatewayError, match="internal error: AttributeError") as err:
        asyncio.run(gw.chat(OWN, MSG, data_policy=OPEN, call_id_sink=ids))
    [rec] = gw.call_log.read()
    assert rec.status is CallStatus.ERROR and rec.error_code == "internal_error"
    assert err.value.call_ids == ids == [rec.call_id] and MARKER not in gw.call_log.path.read_text()


# ---------------------------------------------------------------- 4. replay pinning


def _own_info(gw):
    return next(p for p in gw.list_providers() if p.name == OWN)


def test_list_providers_pins_extra_body(make_gateway):
    info = _own_info(make_gateway(FakeServer(["x"])))
    assert info.params["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}}
    assert info.ref().params["extra_body"] == info.params["extra_body"]


def test_ref_from_list_providers_runs(make_gateway):
    server = FakeServer([json.dumps(GOOD)])
    gw = make_gateway(server)
    asyncio.run(run_node(gw, _own_info(gw).ref(), t1_department_context("o-x"), t1_department_inputs()))
    assert len(server.requests) == 1


@pytest.mark.parametrize("params, code", [
    ({"prompt_version": "gw-1"}, "prompt_revision_mismatch"),
    ({"extra_body": {"chat_template_kwargs": {"enable_thinking": True}}}, "extra_body_mismatch"),
])
def test_ref_pinning_another_prompt_or_extra_body_is_refused(make_gateway, params, code):
    server = FakeServer([json.dumps(GOOD)])
    gw = make_gateway(server)
    ref = _own_info(gw).ref(params)
    with pytest.raises(RevisionMismatchError) as err:
        asyncio.run(run_node(gw, ref, t1_department_context("o-x"), t1_department_inputs()))
    assert server.requests == [] and err.value.code == code
    blocked(gw.call_log.read(), code)


def test_chat_refuses_a_prompt_revision_the_ref_does_not_pin(make_gateway):
    server = FakeServer(["hi"])
    gw = make_gateway(server)
    ref = _own_info(gw).ref({"prompt_version": "gw-1"})
    with pytest.raises(RevisionMismatchError):
        asyncio.run(gw.chat(ref, MSG, data_policy=OPEN, prompt_revision=PROMPT_VERSION))
    assert server.requests == []
    blocked(gw.call_log.read(), "prompt_revision_mismatch")


# ---------------------------------------------------------------- 5. no content in params or finish_reason


def test_finish_reason_is_mapped_to_a_fixed_set(make_gateway):
    odd = completion("hi")
    odd["choices"][0]["finish_reason"] = MARKER
    gw = make_gateway(FakeServer([httpx.Response(200, json=odd), "hi"]))
    r = asyncio.run(gw.chat(OWN, MSG, data_policy=OPEN))
    assert r.finish_reason is FinishReason.OTHER
    asyncio.run(gw.chat(OWN, MSG, data_policy=OPEN))
    assert [x.finish_reason for x in gw.call_log.read()] == [FinishReason.OTHER, FinishReason.STOP]
    assert MARKER not in gw.call_log.path.read_text()


def test_only_allowlisted_params_are_logged(make_gateway):
    gw = make_gateway(FakeServer(["hi"]))
    ref = ProviderRef(kind=ProviderKind.OWN_MODEL, name=OWN, model_version=OWN_REV,
                      params={"temperature": 0.2, "note": MARKER, "stop": [MARKER], "seed": MARKER})
    asyncio.run(gw.chat(ref, MSG, data_policy=OPEN, prompt_revision=f"gw 2 {MARKER}"))
    [rec] = gw.call_log.read()
    assert rec.params["temperature"] == 0.2 and "note" not in rec.params and "seed" not in rec.params
    assert "stop" not in rec.params and len(rec.params["stop_sha256"]) == 64
    assert "extra_body" not in rec.params and len(rec.params["extra_body_sha256"]) == 64
    assert rec.prompt_revision is None
    assert MARKER not in gw.call_log.path.read_text()


def test_safe_params_shapes():
    out = safe_params({"response_format": {"type": MARKER}, "response_schema": "x y", "max_tokens": True,
                       "prompt_version": "gw-2", "response_schema_sha256": "z" * 64})
    assert out == {"response_format": "other", "max_tokens": True, "prompt_version": "gw-2"}


# ---------------------------------------------------------------- 6. call budget (max_calls)


BAD = json.dumps({**GOOD, "cites": []})


def _t1(gw, **kw):
    return run_node(gw, OWN, t1_department_context("o-x"), t1_department_inputs(), **kw)


@pytest.mark.parametrize("max_calls, expected", [(None, 2), (1, 1), (2, 2), (5, 2)])
def test_max_calls_bounds_dispatch(make_gateway, max_calls, expected):
    server = FakeServer([BAD])
    gw = make_gateway(server)
    with pytest.raises(InvalidOutputError) as err:
        asyncio.run(_t1(gw, max_calls=max_calls))
    assert len(server.requests) == expected == len(err.value.call_ids)


def test_max_calls_below_one_is_rejected_before_anything(make_gateway):
    server = FakeServer([BAD])
    gw = make_gateway(server)
    with pytest.raises(ValueError):
        asyncio.run(_t1(gw, max_calls=0))
    assert server.requests == [] and gw.call_log.read() == []


def test_structured_never_exceeds_its_budget(make_gateway):
    server = FakeServer(["not json"])
    gw = make_gateway(server)
    args = {"validate": lambda raw: (None, "bad"), "schema": SCHEMA, "schema_name": "x", "data_policy": OPEN}
    with pytest.raises(InvalidOutputError):
        asyncio.run(gw.structured(OWN, MSG, retries=2, **args))
    assert len(server.requests) == 3
    with pytest.raises(InvalidOutputError):
        asyncio.run(gw.structured(OWN, MSG, retries=2, max_calls=2, **args))
    assert len(server.requests) == 5


def test_transient_error_during_repair_leaves_only_the_remaining_budget(make_gateway):
    server = FakeServer([BAD, httpx.Response(503), BAD])
    gw = make_gateway(server)
    with pytest.raises(ProviderCallError) as err:
        asyncio.run(_t1(gw))
    assert err.value.transient and len(err.value.call_ids) == 2
    remaining = 3 - len(err.value.call_ids)  # an Executor budget of 3 calls
    with pytest.raises(InvalidOutputError):
        asyncio.run(_t1(gw, max_calls=remaining))
    assert len(server.requests) == 3  # one more call, no fresh repair


# ---------------------------------------------------------------- 7. network


def test_injected_clients_that_redirect_or_trust_env_are_refused(tmp_path):
    sink = JsonlCallSink(tmp_path / "calls.jsonl")
    with pytest.raises(ValueError, match="redirects"):
        Gateway(registry(), sink, http_client=httpx.AsyncClient(follow_redirects=True, trust_env=False))
    with pytest.raises(ValueError, match="environment"):
        Gateway(registry(), sink, http_client=httpx.AsyncClient())


def test_default_clients_ignore_env_proxies_and_redirects(tmp_path):
    gw = Gateway(registry(), JsonlCallSink(tmp_path / "calls.jsonl"))
    sdk = gw._client(gw.registry.get(OWN))
    assert isinstance(sdk, openai.AsyncOpenAI)
    assert sdk._client.trust_env is False and sdk._client.follow_redirects is False
    assert gw.http().trust_env is False and gw.http().follow_redirects is False


@pytest.mark.parametrize("url", [
    "http://fake.test/v1/../admin", "http://fake.test/v1/./x", "http://fake.test/v1/%2e%2e/admin",
    "http://fake.test/v1/%2E/x", "http://fake.test/v1%2fx", "http://fake.test/v1/a%2Fb", "http://fake.test/v1/a\\b",
])
def test_allowlist_rejects_dot_segments_and_encoded_slashes(url):
    assert not base_url_allowed(url, ["http://fake.test/v1"])
    assert base_url_allowed("http://fake.test/v1/chat", ["http://fake.test/v1"])


def test_dot_segment_entries_never_match():
    assert not base_url_allowed("http://fake.test/admin", ["http://fake.test/v1/.."])


# ---------------------------------------------------------------- 8. error classification


def test_http_408_is_transient(make_gateway):
    gw = make_gateway(FakeServer([httpx.Response(408)]))
    with pytest.raises(ProviderCallError) as err:
        asyncio.run(gw.chat(OWN, MSG, data_policy=OPEN))
    assert err.value.code == "http_408" and err.value.transient


def test_specialist_408_is_transient(make_gateway):
    item = cxr()
    gw = make_gateway(FakeServer([httpx.Response(408)]),
                      file_resolver=MemoryFiles({(item.patient_id, item.file.uri): PNG}))
    with pytest.raises(ProviderCallError) as err:
        asyncio.run(run_node(gw, SPECIALIST, CXR_CTX, [item]))
    assert err.value.code == "http_408" and err.value.transient


class RaisingFiles:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    async def read(self, patient_id, file, *, max_bytes):
        raise self.exc


def test_file_store_unavailable_is_transient(make_gateway):
    server = FakeServer([httpx.Response(200, json=SPEC_REPLY)])
    gw = make_gateway(server, file_resolver=RaisingFiles(FileStorageUnavailable("s3://bucket/key timed out")))
    with pytest.raises(FileUnavailableError) as err:
        asyncio.run(run_node(gw, SPECIALIST, CXR_CTX, [cxr()]))
    assert server.requests == [] and err.value.transient and "s3://" not in str(err.value)
    blocked(gw.call_log.read(), "file_unavailable")


def test_file_refused_by_the_store_is_terminal(make_gateway):
    server = FakeServer([httpx.Response(200, json=SPEC_REPLY)])
    gw = make_gateway(server, file_resolver=RaisingFiles(FileRefused("not this patient's file")))
    with pytest.raises(InputRefusedError) as err:
        asyncio.run(run_node(gw, SPECIALIST, CXR_CTX, [cxr()]))
    assert server.requests == [] and not err.value.transient
    blocked(gw.call_log.read(), "image_refused")


def _unsupported_protocol(request):
    raise httpx.UnsupportedProtocol("Request URL has an unsupported protocol 'ftp://'.")


def test_unsupported_scheme_is_a_terminal_config_error_on_chat(make_gateway):
    gw = make_gateway(FakeServer([_unsupported_protocol]))
    with pytest.raises(ProviderCallError) as err:
        asyncio.run(gw.chat(OWN, MSG, data_policy=OPEN))
    assert err.value.code == "config_error" and not err.value.transient


def test_unsupported_scheme_is_a_terminal_config_error_on_specialist(make_gateway):
    item = cxr()
    gw = make_gateway(FakeServer([_unsupported_protocol]),
                      file_resolver=MemoryFiles({(item.patient_id, item.file.uri): PNG}))
    with pytest.raises(ProviderCallError) as err:
        asyncio.run(run_node(gw, SPECIALIST, CXR_CTX, [item]))
    assert err.value.code == "config_error" and not err.value.transient


def test_registry_refuses_non_http_base_urls():
    with pytest.raises(ValueError, match="http or https"):
        ProviderRegistry([ProviderConfig(name="x", kind=ProviderKind.SPECIALIST_MODEL, revision="r",
                                         tasks=tasks("reader_cxr"), base_url="ftp://cxr.test/read",
                                         modalities=frozenset({"image_2d"}))])


# ---------------------------------------------------------------- 9. JSONL start is fsynced before egress


def test_jsonl_start_is_fsynced_before_the_request(tmp_path, monkeypatch):
    from medx_gateway import calllog

    events: list[str] = []
    real = calllog.os.fsync
    monkeypatch.setattr(calllog.os, "fsync", lambda fd: (events.append("fsync"), real(fd))[1])

    def reply(request):
        events.append("request")
        return httpx.Response(200, json=completion("hi"))

    gw = gateway_with(FakeServer([reply]), tmp_path)
    asyncio.run(gw.chat(OWN, MSG, data_policy=OPEN))
    assert events[:2] == ["fsync", "request"]


# ---------------------------------------------------------------- 10. unknown Provider


def test_unknown_provider_ref_is_a_blocked_attempt(make_gateway):
    server = FakeServer([json.dumps(GOOD)])
    gw = make_gateway(server)
    ref = ProviderRef(kind=ProviderKind.OWN_MODEL, name="no-such-model", model_version="r1")
    with pytest.raises(UnknownProviderError) as err:
        asyncio.run(run_node(gw, ref, t1_department_context("o-x"), t1_department_inputs()))
    assert server.requests == [] and not err.value.transient
    rec = blocked(gw.call_log.read(), "unknown_provider")
    assert rec.provider_name == "no-such-model" and rec.provider_kind is ProviderKind.OWN_MODEL
    assert rec.pinned_revision == "r1" and err.value.call_ids == [rec.call_id]


def test_unknown_bare_name_on_chat_is_a_blocked_attempt(make_gateway):
    server = FakeServer(["hi"])
    gw = make_gateway(server)
    with pytest.raises(UnknownProviderError):
        asyncio.run(gw.chat(f"bad name {MARKER}", MSG, data_policy=OPEN))
    assert server.requests == []
    rec = blocked(gw.call_log.read(), "unknown_provider")
    assert rec.provider_kind is None and MARKER not in gw.call_log.path.read_text()


def test_specialist_url_constant_is_on_the_test_local_only_list():
    assert base_url_allowed(SPECIALIST_URL, registry().local_only_allowlist)
