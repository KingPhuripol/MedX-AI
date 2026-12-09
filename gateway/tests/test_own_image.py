"""An own_model Provider that declares image input (MedGemma 2 E4B) reads a CXR into Findings.

Fake OpenAI-compatible transport, no network. The image goes out as an image content part with the checked
bytes; local_only data goes only when the base URL is on the local-only allowlist."""

import asyncio
import base64
import hashlib
import json
import os
from datetime import UTC, datetime

import pytest
from conftest import PNG, FakeServer, MemoryFiles, client, cxr
from medx_contracts.common import SourceKind, TypeName
from medx_contracts.model_io import RunContext
from medx_contracts.nodes import IMAGE_INPUT_PARAM, NodeKind, ProviderKind, produces

from medx_gateway.calllog import CallStatus, JsonlCallSink
from medx_gateway.config import GatewaySettings
from medx_gateway.errors import InputRefusedError, PolicyError, UnsupportedError
from medx_gateway.gateway import Gateway
from medx_gateway.registry import (
    LLM_TEXT_TASKS,
    Modality,
    ProviderConfig,
    ProviderRegistry,
    build_registry,
    list_providers,
    tasks,
)
from medx_gateway.tasks import run_node

MEDGEMMA = "medgemma-2-e4b"
REV = "medgemma-2-e4b-it-2026-12"
URL = "http://gpu.test:8003/v1"
T = datetime(2026, 12, 9, tzinfo=UTC)
CTX = RunContext(graph_id="g-t2", node_id="read_cxr", kind=NodeKind.READER_CXR, produced_at=T, id_prefix="o-cxr")
REPLY = {"status": "ok", "summary": "No acute findings.",
         "findings": [{"label": "pleural effusion", "status": "absent", "evidence": ["it-cxr"]}], "cites": ["it-cxr"]}
TEXT_ONLY = frozenset({Modality.TEXT})
IMAGE_MODALITIES = frozenset({Modality.TEXT, Modality.IMAGE_2D})


def medgemma(modalities=IMAGE_MODALITIES, name=MEDGEMMA) -> ProviderConfig:
    served = LLM_TEXT_TASKS | (tasks("reader_cxr") if Modality.IMAGE_2D in modalities else frozenset())
    return ProviderConfig(name=name, kind=ProviderKind.OWN_MODEL, revision=REV, base_url=URL, model="medgemma-2-e4b",
                          tasks=served, modalities=modalities, timeout_s=5.0, params={"temperature": 0.0})


def gateway(tmp_path, server, *, local_only=(URL,), files=None, provider=None) -> Gateway:
    reg = ProviderRegistry([provider or medgemma()], local_only_allowlist=list(local_only))
    return Gateway(reg, JsonlCallSink(tmp_path / "calls.jsonl"), http_client=client(server), file_resolver=files)


def files_for(item, data=PNG) -> MemoryFiles:
    return MemoryFiles({(item.patient_id, item.file.uri): data})


def test_registry_accepts_reader_cxr_on_an_own_model_only_with_image_input():
    ProviderRegistry([medgemma()])
    with pytest.raises(ValueError, match="ImageTokens"):
        ProviderRegistry([medgemma().model_copy(update={"modalities": TEXT_ONLY})])
    with pytest.raises(ValueError, match="3D volumes"):
        ProviderRegistry([medgemma().model_copy(update={"tasks": tasks("reader_ct_mri")})])


def test_provider_info_tells_the_compiler_the_own_model_takes_images():
    reg = ProviderRegistry([medgemma(), medgemma(TEXT_ONLY, "text-only")])
    infos = {p.name: p for p in list_providers(reg)}
    assert infos[MEDGEMMA].params[IMAGE_INPUT_PARAM] is True and infos[MEDGEMMA].supports(NodeKind.READER_CXR)
    assert IMAGE_INPUT_PARAM not in infos["text-only"].params
    ref = infos[MEDGEMMA].ref()
    assert produces(NodeKind.READER_CXR, ref.kind, params=ref.params) == {TypeName.FINDINGS}
    ref = infos["text-only"].ref()
    assert produces(NodeKind.READER_CXR, ref.kind, params=ref.params) == {TypeName.IMAGE_TOKENS}


def test_default_providers_file_has_medgemma_and_skips_it_when_unset(monkeypatch):
    for k in [k for k in os.environ if k.startswith("MEDX_GATEWAY_")]:
        monkeypatch.delenv(k)
    assert MEDGEMMA not in build_registry(GatewaySettings(_env_file=None))
    for k, v in {"BASE_URL": URL, "MODEL": "google/medgemma-2-E4B-it", "REVISION": REV, "API_KEY": "k"}.items():
        monkeypatch.setenv(f"MEDX_GATEWAY_MEDGEMMA_{k}", v)
    cfg = build_registry(GatewaySettings(_env_file=None)).get(MEDGEMMA)
    assert cfg.kind is ProviderKind.OWN_MODEL and cfg.modalities == IMAGE_MODALITIES
    assert {str(t) for t in cfg.tasks} >= {"reader_cxr", "reader_text", "reasoning:care"}
    assert cfg.api_key.get_secret_value() == "k" and cfg.model == "google/medgemma-2-E4B-it"


def test_cxr_goes_out_as_an_image_part_with_the_checked_bytes_and_comes_back_as_findings(tmp_path):
    server = FakeServer([json.dumps(REPLY)])
    item = cxr()
    gw = gateway(tmp_path, server, files=files_for(item))
    ref = list_providers(gw)[0].ref()  # pinned like the Compiler does, image_input included
    r = asyncio.run(run_node(gw, ref, CTX, [item]))
    body = server.bodies()[0]
    user = body["messages"][-1]["content"]
    assert body["model"] == "medgemma-2-e4b"
    assert user[0]["type"] == "text" and "[it-cxr] CXRImage (image attached)" in user[0]["text"]
    assert user[1] == {"type": "image_url",
                       "image_url": {"url": "data:image/png;base64," + base64.b64encode(PNG).decode()}}
    (out,) = r.outputs
    assert out.output_type is TypeName.FINDINGS and out.read_types == [TypeName.CXR_IMAGE] and out.cites == ["it-cxr"]
    [rec] = gw.call_log.read()
    assert rec.status is CallStatus.OK and rec.attachment_sha256 == [hashlib.sha256(PNG).hexdigest()]
    assert base64.b64encode(PNG).decode() not in gw.call_log.path.read_text()


def test_wrong_bytes_are_refused_before_any_request(tmp_path):
    server = FakeServer([json.dumps(REPLY)])
    item = cxr()
    gw = gateway(tmp_path, server, files=files_for(item, data=PNG + b"tampered"))
    with pytest.raises(InputRefusedError, match="sha256"):
        asyncio.run(run_node(gw, MEDGEMMA, CTX, [item]))
    assert server.requests == []


def test_local_only_image_is_refused_when_the_base_url_is_not_allowlisted(tmp_path):
    server = FakeServer([json.dumps(REPLY)])
    item = cxr(source=SourceKind.MIMIC_CXR)  # synthetic bytes, but marked local_only by their source
    files = files_for(item)
    gw = gateway(tmp_path, server, local_only=["http://other.test/v1"], files=files)
    with pytest.raises(PolicyError, match="allowlist"):
        asyncio.run(run_node(gw, MEDGEMMA, CTX, [item]))
    assert server.requests == [] and files.reads == []
    [rec] = gw.call_log.read()
    assert rec.status is CallStatus.REFUSED and rec.error_code == "local_only_not_allowlisted" and not rec.egress


def test_local_only_image_is_refused_when_nothing_is_allowlisted(tmp_path):
    item = cxr(source=SourceKind.MIMIC_CXR)
    gw = gateway(tmp_path, FakeServer([json.dumps(REPLY)]), local_only=(), files=files_for(item))
    with pytest.raises(PolicyError):
        asyncio.run(run_node(gw, MEDGEMMA, CTX, [item]))


def test_local_only_image_is_allowed_when_the_base_url_is_allowlisted(tmp_path):
    server = FakeServer([json.dumps(REPLY)])
    item = cxr(source=SourceKind.MIMIC_CXR)
    gw = gateway(tmp_path, server, files=files_for(item))
    r = asyncio.run(run_node(gw, MEDGEMMA, CTX, [item]))
    assert len(server.requests) == 1 and r.outputs[0].output_type is TypeName.FINDINGS
    assert r.outputs[0].data_policy.value == "local_only"


def test_a_text_only_own_model_still_refuses_images(tmp_path):
    server = FakeServer([json.dumps(REPLY)])
    item = cxr()
    gw = gateway(tmp_path, server, files=files_for(item), provider=medgemma(TEXT_ONLY))
    with pytest.raises(UnsupportedError):
        asyncio.run(run_node(gw, MEDGEMMA, CTX, [item]))
    assert server.requests == []
