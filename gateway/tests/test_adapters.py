"""The specialist, rules and image paths, against fake transports and an in-memory FileResolver."""

import asyncio
import base64
import hashlib
import json
from datetime import UTC, datetime

import httpx
import pytest
from conftest import EXTERNAL, JPEG, PNG, SPEC_REV, SPECIALIST, SPECIALIST_URL, FakeServer, MemoryFiles, cxr
from medx_contracts.common import DataPolicy, ImageFormat, SourceKind, TypeName
from medx_contracts.examples import demo_t1_outputs
from medx_contracts.model_io import RunContext
from medx_contracts.nodes import NodeKind
from medx_contracts.outputs import Alert, Alerts, AlertSeverity, CaseSummary

from medx_gateway.calllog import CallStatus
from medx_gateway.errors import (
    GatewayTimeout,
    InputRefusedError,
    InvalidOutputError,
    ProviderCallError,
    UnsupportedError,
)
from medx_gateway.tasks import run_node

T = datetime(2026, 11, 1, tzinfo=UTC)
MARKER = "PATIENT-TEXT-MARKER"
CXR_CTX = RunContext(graph_id="g-t2", node_id="read_cxr", kind=NodeKind.READER_CXR, produced_at=T, id_prefix="o-cxr")
SPEC_REPLY = {"status": "ok", "summary": "No acute cardiopulmonary findings.",
              "findings": [{"label": "pleural effusion", "status": "absent", "evidence": ["it-cxr"]}],
              "cites": ["it-cxr"]}


def files_for(*items, data: bytes = PNG) -> MemoryFiles:
    return MemoryFiles({(x.patient_id, x.file.uri): data for x in items})


def json_reply(body, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=body)


# ---------------------------------------------------------------- specialist


def test_specialist_returns_findings_for_a_cxr(make_gateway):
    server = FakeServer([json_reply(SPEC_REPLY)])
    item = cxr()
    gw = make_gateway(server, file_resolver=files_for(item))
    r = asyncio.run(run_node(gw, SPECIALIST, CXR_CTX, [item]))
    [req] = server.requests
    assert str(req.url) == SPECIALIST_URL and req.headers["authorization"] == "Bearer sk-test-not-real"
    body = json.loads(req.content)
    assert body["task"] == "reader_cxr" and body["revision"] == SPEC_REV and body["input_ids"] == ["it-cxr"]
    [img] = body["images"]
    assert img["content_type"] == "image/png" and base64.b64decode(img["data_base64"]) == PNG
    assert img["sha256"] == hashlib.sha256(PNG).hexdigest()
    [out] = r.outputs
    assert out.output_type is TypeName.FINDINGS and out.read_types == [TypeName.CXR_IMAGE] and out.cites == ["it-cxr"]
    assert r.revision == SPEC_REV and r.data_policy is DataPolicy.EXTERNAL_ALLOWED
    [rec] = gw.call_log.read()
    assert rec.status is CallStatus.OK and rec.adapter == "specialist" and rec.egress
    assert rec.attachment_sha256 == [img["sha256"]] and rec.call_id in r.call_ids
    assert "data_base64" not in gw.call_log.path.read_text()


def test_specialist_may_read_local_only_images(make_gateway):
    item = cxr(source=SourceKind.MIMIC_CXR)
    gw = make_gateway(FakeServer([json_reply(SPEC_REPLY)]), file_resolver=files_for(item))
    r = asyncio.run(run_node(gw, SPECIALIST, CXR_CTX, [item]))
    assert r.data_policy is DataPolicy.LOCAL_ONLY and r.outputs[0].data_policy is DataPolicy.LOCAL_ONLY


def test_specialist_invalid_reply_fails_without_repair(make_gateway):
    server = FakeServer([json_reply({**SPEC_REPLY, "cites": [f"it-{MARKER}"]})])
    item = cxr()
    gw = make_gateway(server, file_resolver=files_for(item))
    with pytest.raises(InvalidOutputError) as err:
        asyncio.run(run_node(gw, SPECIALIST, CXR_CTX, [item]))
    assert len(server.requests) == 1  # deterministic: no repair attempt
    [rec] = gw.call_log.read()
    assert rec.status is CallStatus.INVALID_OUTPUT and rec.error == "check_output: unknown_cites"
    assert err.value.call_ids == [rec.call_id] and MARKER not in gw.call_log.path.read_text()


@pytest.mark.parametrize(("reply", "exc", "code", "transient"), [
    (json_reply({"error": MARKER}, 503), ProviderCallError, "http_503", True),
    (json_reply({"error": MARKER}, 400), ProviderCallError, "http_400", False),
    (httpx.Response(307, headers={"location": "http://elsewhere.test/"}), ProviderCallError, "redirect_refused", False),
    (httpx.Response(200, content=b"{not json " + MARKER.encode()), InvalidOutputError, "validation", False),
])
def test_specialist_errors_are_logged_safely(make_gateway, reply, exc, code, transient):
    item = cxr()
    server = FakeServer([reply])
    gw = make_gateway(server, file_resolver=files_for(item))
    with pytest.raises(exc) as err:
        asyncio.run(run_node(gw, SPECIALIST, CXR_CTX, [item]))
    assert len(server.requests) == 1 and err.value.code == code and err.value.transient is transient
    [rec] = gw.call_log.read()
    assert rec.error_code == code and MARKER not in gw.call_log.path.read_text() and MARKER not in str(err.value)


def test_specialist_timeout(make_gateway):
    def slow(request):
        raise httpx.ReadTimeout("timed out", request=request)

    item = cxr()
    gw = make_gateway(FakeServer([slow]), file_resolver=files_for(item))
    with pytest.raises(GatewayTimeout):
        asyncio.run(run_node(gw, SPECIALIST, CXR_CTX, [item]))
    assert gw.call_log.read()[0].status is CallStatus.TIMEOUT


# ---------------------------------------------------------------- images


def test_external_cxr_attaches_the_checked_image(make_gateway):
    reply = {"status": "ok", "summary": "Clear lungs.", "findings": [], "cites": ["it-cxr"]}
    server = FakeServer([json.dumps(reply)])
    item = cxr(JPEG, fmt=ImageFormat.JPEG, content_type="image/jpeg")
    gw = make_gateway(server, file_resolver=files_for(item, data=JPEG))
    r = asyncio.run(run_node(gw, EXTERNAL, CXR_CTX, [item]))
    user = server.bodies()[0]["messages"][-1]["content"]
    assert user[0]["type"] == "text" and "[it-cxr] CXRImage (image attached)" in user[0]["text"]
    assert user[1] == {"type": "image_url",
                       "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(JPEG).decode()}}
    assert r.outputs[0].read_types == [TypeName.CXR_IMAGE]
    [rec] = gw.call_log.read()
    assert rec.attachment_sha256 == [hashlib.sha256(JPEG).hexdigest()]
    assert base64.b64encode(JPEG).decode() not in gw.call_log.path.read_text()


@pytest.mark.parametrize(("make_item", "data", "max_bytes", "code"), [
    (lambda: cxr(), PNG, 8, "image_too_large"),
    (lambda: cxr(size_bytes=10_000), PNG, 1_000, "image_too_large"),
    (lambda: cxr(b"other bytes"), PNG, 10_000, "image_hash_mismatch"),
    (lambda: cxr(JPEG), JPEG, 10_000, "image_format"),  # JPEG bytes declared as PNG
    (lambda: cxr(fmt=ImageFormat.DICOM), PNG, 10_000, "image_format"),
    (lambda: cxr(content_type="image/gif"), PNG, 10_000, "image_format"),
])
def test_bad_images_are_refused_before_any_request(make_gateway, make_item, data, max_bytes, code):
    item = make_item()
    server = FakeServer([json_reply(SPEC_REPLY)])
    gw = make_gateway(server, file_resolver=files_for(item, data=data), max_image_bytes=max_bytes)
    with pytest.raises(InputRefusedError) as err:
        asyncio.run(run_node(gw, SPECIALIST, CXR_CTX, [item]))
    assert server.requests == [] and err.value.code == code
    [rec] = gw.call_log.read()
    assert rec.status is CallStatus.REFUSED and rec.error_code == code and not rec.egress


def test_resolver_errors_do_not_leak_storage_text(make_gateway):
    item = cxr()
    server = FakeServer([json_reply(SPEC_REPLY)])
    gw = make_gateway(server, file_resolver=MemoryFiles())  # resolver refuses: not this patient's file
    with pytest.raises(InputRefusedError, match="PermissionError") as err:
        asyncio.run(run_node(gw, SPECIALIST, CXR_CTX, [item]))
    assert server.requests == [] and item.file.uri in err.value.detail
    assert item.file.uri not in str(err.value) and item.file.uri not in gw.call_log.path.read_text()


def test_images_need_a_resolver(make_gateway):
    server = FakeServer([json_reply(SPEC_REPLY)])
    gw = make_gateway(server)
    with pytest.raises(UnsupportedError, match="FileResolver"):
        asyncio.run(run_node(gw, SPECIALIST, CXR_CTX, [cxr()]))
    assert server.requests == []


# ---------------------------------------------------------------- rules

RF_CTX = RunContext(graph_id="g-demo-t1", node_id="red_flag", kind=NodeKind.RED_FLAG, produced_at=T, id_prefix="o-rf")


def rf_inputs():
    out = demo_t1_outputs()
    return [out["read_text"], out["read_vitals"]]


def spo2_rule(ctx: RunContext, inputs: list):
    vitals = next(x for x in inputs if x.output_id == "o-t1-vitals")
    return [Alerts(output_id=f"{ctx.id_prefix}-alerts", graph_id=ctx.graph_id, node_id=ctx.node_id,
                   produced_at=ctx.produced_at, cites=[vitals.output_id], rule_set_version="test-1",
                   data_policy=DataPolicy.EXTERNAL_ALLOWED,
                   alerts=[Alert(rule_id="vitals.spo2_lt_92", severity=AlertSeverity.WARNING, message="SpO2 91%",
                                 evidence=[vitals.output_id])])]


def test_rules_run_in_process_and_are_logged(make_gateway):
    server = FakeServer(["x"])
    gw = make_gateway(server)
    gw.register_rule("rules:spo2", spo2_rule, revision="test-1", tasks_=["red_flag"])
    r = asyncio.run(run_node(gw, "rules:spo2", RF_CTX, rf_inputs()))
    assert server.requests == []
    [out] = r.outputs
    assert out.output_type is TypeName.ALERTS and r.revision == "test-1" and r.response is None
    assert not r.abstained_by_rule
    [rec] = gw.call_log.read()
    assert rec.adapter == "rules" and rec.egress is False and rec.status is CallStatus.OK and r.call_ids == [rec.call_id]
    assert any(p.name == "rules:spo2" and p.tasks == ["red_flag"] for p in gw.list_providers())


def test_async_rule_handler_and_policy_inheritance(make_gateway):
    async def handler(ctx, inputs):
        return spo2_rule(ctx, inputs)

    gw = make_gateway(FakeServer(["x"]))
    gw.register_rule("rules:spo2", handler, revision="test-1", tasks_=["red_flag"])
    inputs = rf_inputs()
    inputs[0] = inputs[0].model_copy(update={"data_policy": DataPolicy.LOCAL_ONLY})
    r = asyncio.run(run_node(gw, "rules:spo2", RF_CTX, inputs))
    assert r.outputs[0].data_policy is DataPolicy.LOCAL_ONLY  # the handler said external_allowed


def test_rule_handler_that_raises(make_gateway):
    def broken(ctx, inputs):
        raise RuntimeError(MARKER)

    gw = make_gateway(FakeServer(["x"]))
    gw.register_rule("rules:broken", broken, revision="1", tasks_=["red_flag"])
    with pytest.raises(ProviderCallError, match="rule handler raised RuntimeError") as err:
        asyncio.run(run_node(gw, "rules:broken", RF_CTX, rf_inputs()))
    assert err.value.code == "rule_error" and MARKER in err.value.detail
    [rec] = gw.call_log.read()
    assert rec.status is CallStatus.ERROR and MARKER not in gw.call_log.path.read_text()


def test_rule_outputs_are_checked(make_gateway):
    def wrong(ctx, inputs):
        return [CaseSummary(output_id="o-x", graph_id=ctx.graph_id, node_id=ctx.node_id, produced_at=ctx.produced_at,
                            cites=["it-invented"], summary="x", data_policy=DataPolicy.EXTERNAL_ALLOWED)]

    gw = make_gateway(FakeServer(["x"]))
    gw.register_rule("rules:wrong", wrong, revision="1", tasks_=["red_flag"])
    with pytest.raises(InvalidOutputError) as err:
        asyncio.run(run_node(gw, "rules:wrong", RF_CTX, rf_inputs()))
    assert "output_type_not_allowed" in str(err.value) and "check_output" in str(err.value)
    assert gw.call_log.read()[0].status is CallStatus.INVALID_OUTPUT


def test_rules_entry_without_a_handler_is_refused(make_gateway):
    gw = make_gateway(FakeServer(["x"]))
    with pytest.raises(UnsupportedError, match="no rules handler"):
        asyncio.run(run_node(gw, "rules:redflag", RF_CTX, rf_inputs()))
    assert gw.call_log.read()[0].error_code == "no_rule_handler"
