"""Gateway.dispatch(): Provider pinning, capability checks, the data-policy guard and output policy.

Every refusal must be a blocked attempt in the call log with zero outbound HTTP requests.
"""

import asyncio
import json
from datetime import UTC, datetime

import pytest
from conftest import EXT_REV, EXTERNAL, OWN, OWN_REV, SPECIALIST, FakeServer, MemoryFiles, cxr
from medx_contracts.common import DataPolicy, Source, SourceKind, TypeName
from medx_contracts.data import ClinicalText, CTVolume, TextKind
from medx_contracts.examples import demo_t1_outputs
from medx_contracts.graph import ProviderRef
from medx_contracts.model_io import RunContext
from medx_contracts.nodes import NodeKind, ProviderKind
from medx_contracts.outputs import ImageTokens

from medx_gateway.calllog import CallLink, CallStatus
from medx_gateway.errors import (
    GatewayError,
    InputRefusedError,
    PolicyError,
    RevisionMismatchError,
    UnsupportedError,
)
from medx_gateway.tasks import run_node, t1_department_context, t1_department_inputs

GOOD = {"status": "ok", "summary": "Dyspnea and fever; SpO2 91%.", "department": "emergency",
        "rationale": "Hypoxia with a Red-flag alert.", "cites": ["o-t1-text", "o-t1-vitals", "o-t1-alerts"]}
READER = {"status": "ok", "summary": "Dyspnea for 2 days.", "findings": [{"label": "dyspnea", "evidence": ["it-x"]}],
          "cites": ["it-x"]}
T = datetime(2026, 11, 1, tzinfo=UTC)


def ref(name: str, kind: ProviderKind, version: str | None) -> ProviderRef:
    return ProviderRef(kind=kind, name=name, model_version=version)


def reader_ctx(kind: NodeKind = NodeKind.READER_TEXT) -> RunContext:
    return RunContext(graph_id="g-x", node_id=kind.value, kind=kind, produced_at=T, id_prefix=f"o-{kind.value}")


def note(source: SourceKind = SourceKind.SYNTHETIC, item_id: str = "it-x", patient: str = "p-x") -> ClinicalText:
    return ClinicalText(item_id=item_id, patient_id=patient, available_at=T, source=Source(kind=source),
                        kind=TextKind.CLINICAL_NOTE, text="placeholder")


def blocked(gw, code: str):
    [rec] = gw.call_log.read()
    assert rec.status is CallStatus.REFUSED and rec.egress is False and rec.error_code == code
    return rec


# ---------------------------------------------------------------- 1. identity and pinning


def test_pinned_revision_must_match_the_registry(make_gateway):
    server = FakeServer([json.dumps(GOOD)])
    gw = make_gateway(server)
    with pytest.raises(RevisionMismatchError, match="registry serves") as err:
        asyncio.run(run_node(gw, ref(OWN, ProviderKind.OWN_MODEL, "old-weights"), t1_department_context("o-x"),
                             t1_department_inputs()))
    assert server.requests == [] and not err.value.transient
    rec = blocked(gw, "revision_mismatch")
    assert err.value.call_ids == [rec.call_id] and rec.pinned_revision == "old-weights" and rec.revision == OWN_REV
    assert rec.graph_id == "g-demo-t1" and rec.node_id == "reasoning"


def test_matching_pin_runs_and_is_recorded(make_gateway):
    gw = make_gateway(FakeServer([json.dumps(GOOD)]))
    r = asyncio.run(run_node(gw, ref(OWN, ProviderKind.OWN_MODEL, OWN_REV), t1_department_context("o-x"),
                             t1_department_inputs()))
    [rec] = gw.call_log.read()
    assert r.revision == OWN_REV and rec.pinned_revision == OWN_REV and rec.status is CallStatus.OK


def test_require_pinned_refuses_unpinned_refs(make_gateway):
    server = FakeServer([json.dumps(GOOD)])
    gw = make_gateway(server, require_pinned=True)
    with pytest.raises(RevisionMismatchError, match="not pinned"):
        asyncio.run(run_node(gw, ref(OWN, ProviderKind.OWN_MODEL, None), t1_department_context("o-x"),
                             t1_department_inputs()))
    assert server.requests == []
    blocked(gw, "revision_unpinned")


def test_chat_also_refuses_a_pin_mismatch(make_gateway):
    server = FakeServer(["hi"])
    gw = make_gateway(server)
    with pytest.raises(RevisionMismatchError):
        asyncio.run(gw.chat(ref(OWN, ProviderKind.OWN_MODEL, "x"), [{"role": "user", "content": "hi"}],
                            data_policy=DataPolicy.EXTERNAL_ALLOWED))
    assert server.requests == []
    blocked(gw, "revision_mismatch")


def test_kind_mismatch_is_blocked(make_gateway):
    server = FakeServer([json.dumps(READER)])
    gw = make_gateway(server)
    with pytest.raises(GatewayError, match="registry says external_model"):
        asyncio.run(run_node(gw, ref(EXTERNAL, ProviderKind.OWN_MODEL, EXT_REV), reader_ctx(), [note()]))
    assert server.requests == []
    blocked(gw, "kind_mismatch")


# ---------------------------------------------------------------- 2. capabilities


def test_unsupported_task_is_refused(make_gateway):
    server = FakeServer([json.dumps(GOOD)])
    gw = make_gateway(server)
    with pytest.raises(UnsupportedError, match="does not serve reasoning:department"):
        asyncio.run(run_node(gw, SPECIALIST, t1_department_context("o-x"), t1_department_inputs()))
    assert server.requests == []
    blocked(gw, "task_unsupported")


def test_input_type_the_node_does_not_accept_is_refused(make_gateway):
    server = FakeServer([json.dumps(READER)])
    gw = make_gateway(server)
    alerts = demo_t1_outputs()["red_flag"]
    with pytest.raises(UnsupportedError, match="Alerts"):
        asyncio.run(run_node(gw, OWN, reader_ctx(), [note(), alerts]))
    assert server.requests == []
    blocked(gw, "input_type_unsupported")


def test_3d_volumes_are_refused(make_gateway):
    server = FakeServer(["x"])
    gw = make_gateway(server, file_resolver=MemoryFiles())
    ct = CTVolume(item_id="it-ct", patient_id="p-x", available_at=T, source=Source(kind=SourceKind.SYNTHETIC),
                  file=cxr().file, format="nifti")
    with pytest.raises(UnsupportedError, match="3D volumes"):
        asyncio.run(run_node(gw, SPECIALIST, reader_ctx(NodeKind.READER_CT_MRI), [ct]))
    assert server.requests == []
    blocked(gw, "volume_3d_unsupported")


def test_image_tokens_inputs_are_refused(make_gateway):
    server = FakeServer([json.dumps(GOOD)])
    gw = make_gateway(server)
    tokens = ImageTokens(output_id="o-tok", graph_id="g-demo-t1", node_id="read_cxr", produced_at=T,
                         data_policy=DataPolicy.LOCAL_ONLY, source_item_id="it-cxr", read_type="CXRImage",
                         encoder="enc", encoder_version="1", n_tokens=4, tensor_uri="file:///x", tensor_sha256="0" * 64)
    with pytest.raises(UnsupportedError, match="ImageTokens"):
        asyncio.run(run_node(gw, OWN, t1_department_context("o-x"), [*t1_department_inputs(), tokens]))
    assert server.requests == []
    blocked(gw, "image_tokens_unsupported")


def test_images_to_a_text_only_provider_are_refused(make_gateway):
    server = FakeServer(["x"])
    gw = make_gateway(server, file_resolver=MemoryFiles())
    with pytest.raises(UnsupportedError):
        asyncio.run(run_node(gw, OWN, reader_ctx(NodeKind.READER_CXR), [cxr()]))
    assert server.requests == []


def test_inputs_from_two_patients_are_refused(make_gateway):
    server = FakeServer([json.dumps(READER)])
    gw = make_gateway(server)
    with pytest.raises(InputRefusedError, match="more than one patient"):
        asyncio.run(run_node(gw, OWN, reader_ctx(), [note(), note(item_id="it-y", patient="p-other")]))
    assert server.requests == []
    blocked(gw, "mixed_patients")


# ---------------------------------------------------------------- 3. data policy (R72)


def test_local_only_never_reaches_an_external_provider(make_gateway):
    server = FakeServer([json.dumps(READER)])
    gw = make_gateway(server)
    with pytest.raises(PolicyError, match="it-mimic") as err:
        asyncio.run(run_node(gw, EXTERNAL, reader_ctx(), [note(), note(SourceKind.MIMIC_IV_NOTE, "it-mimic")]))
    assert server.requests == []  # zero outbound requests
    rec = blocked(gw, "policy_refused")
    assert err.value.call_ids == [rec.call_id] and rec.input_ids == ["it-x", "it-mimic"]


def test_local_only_image_is_refused_before_its_bytes_are_read(make_gateway):
    server = FakeServer([json.dumps(READER)])
    files = MemoryFiles()
    gw = make_gateway(server, file_resolver=files)
    with pytest.raises(PolicyError):
        asyncio.run(run_node(gw, EXTERNAL, reader_ctx(NodeKind.READER_CXR), [cxr(source=SourceKind.MIMIC_CXR)]))
    assert server.requests == [] and files.reads == []


def test_derived_local_only_output_is_refused_for_external(make_gateway):
    server = FakeServer([json.dumps(GOOD)])
    gw = make_gateway(server)
    inputs = t1_department_inputs()
    inputs[1] = inputs[1].model_copy(update={"data_policy": DataPolicy.LOCAL_ONLY})
    with pytest.raises(PolicyError, match="o-t1-vitals"):
        asyncio.run(run_node(gw, EXTERNAL, t1_department_context("o-x"), inputs))
    assert server.requests == []


def test_external_base_url_is_rechecked_at_dispatch(make_gateway):
    server = FakeServer([json.dumps(READER)])
    gw = make_gateway(server)
    gw.registry.external_allowlist = ("https://somewhere-else.test/v1",)  # allowlist tightened after start-up
    with pytest.raises(PolicyError, match="allowlist"):
        asyncio.run(run_node(gw, EXTERNAL, reader_ctx(), [note()]))
    assert server.requests == []
    blocked(gw, "external_not_allowlisted")


def test_external_allowed_synthetic_text_goes_out(make_gateway):
    server = FakeServer([json.dumps(READER)])
    gw = make_gateway(server)
    r = asyncio.run(run_node(gw, EXTERNAL, reader_ctx(), [note()]))
    assert len(server.requests) == 1 and r.data_policy is DataPolicy.EXTERNAL_ALLOWED
    assert r.outputs[0].output_type is TypeName.FINDINGS and r.revision == EXT_REV
    [rec] = gw.call_log.read()
    assert rec.adapter == "external" and rec.data_policy is DataPolicy.EXTERNAL_ALLOWED


def test_outputs_inherit_the_strictest_input_policy(make_gateway):
    gw = make_gateway(FakeServer([json.dumps({**READER, "cites": ["it-x", "it-mimic"]})]))
    r = asyncio.run(run_node(gw, OWN, reader_ctx(), [note(), note(SourceKind.MIMIC_IV_NOTE, "it-mimic")]))
    assert r.data_policy is DataPolicy.LOCAL_ONLY
    assert r.outputs and all(o.data_policy is DataPolicy.LOCAL_ONLY for o in r.outputs)


def test_rule_abstention_records_provider_identity_without_a_call(make_gateway):
    server = FakeServer([json.dumps(GOOD)])
    gw = make_gateway(server)
    inputs = [x for x in t1_department_inputs() if x.output_id != "o-t1-vitals"]
    r = asyncio.run(run_node(gw, OWN, t1_department_context("o-x"), inputs))
    assert r.abstained_by_rule and r.abstained and r.call_ids == [] and server.requests == []
    assert r.provider_name == OWN and r.revision == OWN_REV and gw.call_log.read() == []


def test_link_fields_reach_the_record(make_gateway):
    gw = make_gateway(FakeServer([json.dumps(READER)]))
    link = CallLink(graph_id="ignored", node_run_id="nr-1", voice_session_id="vs-1")
    asyncio.run(run_node(gw, OWN, reader_ctx(), [note()], link=link))
    [rec] = gw.call_log.read()
    assert (rec.graph_id, rec.node_id, rec.node_run_id, rec.voice_session_id) == ("g-x", "reader_text", "nr-1", "vs-1")
