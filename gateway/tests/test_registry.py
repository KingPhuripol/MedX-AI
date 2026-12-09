import json

import pytest
from medx_contracts.nodes import NodeKind, ProviderKind, ReasoningTask

from medx_gateway.config import GatewaySettings
from medx_gateway.registry import (
    AdapterKind,
    Modality,
    NodeTask,
    ProviderConfig,
    ProviderNotFound,
    ProviderRegistry,
    base_url_allowed,
    build_registry,
    list_providers,
    tasks,
)

QWEN, GEMMA = "qwen3.5-9b", "gemma-4-12b"  # names in the default providers file
OWN_ENV = {"MEDX_GATEWAY_QWEN_BASE_URL": "http://q/v1", "MEDX_GATEWAY_QWEN_MODEL": "m",
           "MEDX_GATEWAY_QWEN_REVISION": "qwen-r1"}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """No MEDX_GATEWAY_* from the developer's shell leaks into these tests."""
    import os
    for k in list(os.environ):
        if k.startswith("MEDX_GATEWAY_"):
            monkeypatch.delenv(k)


def settings(monkeypatch=None, env: dict | None = None, **kw) -> GatewaySettings:
    for k, v in (env or {}).items():
        monkeypatch.setenv(k, v)
    return GatewaySettings(_env_file=None, **kw)


def providers_file(tmp_path, *entries) -> str:
    path = tmp_path / "providers.json"
    path.write_text(json.dumps({"providers": list(entries)}))
    return str(path)


def test_default_providers_file_reads_the_existing_env_vars(monkeypatch):
    """The packaged file lists the team's two vLLM models, an external API and the CXR specialist, each
    from its MEDX_GATEWAY_* variables, so an existing .env keeps working."""
    reg = build_registry(settings(monkeypatch, {
        **OWN_ENV, "MEDX_GATEWAY_QWEN_API_KEY": "k1", "MEDX_GATEWAY_QWEN_MODEL": "Qwen/Qwen3.5-9B",
        "MEDX_GATEWAY_GEMMA_BASE_URL": "http://g/v1", "MEDX_GATEWAY_GEMMA_MODEL": "google/gemma-4-12B-it",
        "MEDX_GATEWAY_GEMMA_REVISION": "gemma-2026-11-17", "MEDX_GATEWAY_USER_AGENT": "medx-test/1.0",
    }))
    qwen = reg.get(QWEN)
    assert qwen.kind is ProviderKind.OWN_MODEL and qwen.adapter is AdapterKind.VLLM
    assert qwen.model == "Qwen/Qwen3.5-9B" and qwen.revision == "qwen-r1"
    assert qwen.api_key.get_secret_value() == "k1"
    assert qwen.headers == {"User-Agent": "medx-test/1.0"}
    assert qwen.extra_body == {"chat_template_kwargs": {"enable_thinking": False}}
    assert NodeTask(kind=NodeKind.REASONING, task=ReasoningTask.DEPARTMENT) in qwen.tasks
    assert qwen.modalities == {Modality.TEXT}
    assert reg.get(GEMMA).base_url == "http://g/v1"
    assert reg.names() == [GEMMA, QWEN]  # unset external and specialist entries are skipped; rules come later


def test_any_model_is_an_entry_not_code(tmp_path, monkeypatch):
    """A new model (e.g. Gemma 4 31B with a LoRA adapter) is a new entry: no code change."""
    path = providers_file(tmp_path, {
        "name": "gemma4-31b-medx-lora", "kind": "own_model", "base_url": "${BIG_URL}", "model": "medx-lora-3",
        "revision": "gemma-4-31b+lora-3", "api_key_env": "BIG_KEY", "params": {"temperature": 0.2},
        "tasks": ["reader_text", "reasoning:care"],
    })
    reg = build_registry(settings(monkeypatch, {"BIG_URL": "http://big/v1", "BIG_KEY": "k"}, providers_file=path))
    p = reg.get("gemma4-31b-medx-lora")
    assert p.base_url == "http://big/v1" and p.model == "medx-lora-3" and p.extra_body == {}
    assert p.params["temperature"] == 0.2 and p.tasks == tasks("reader_text", "reasoning:care")


def test_revision_is_required_for_configured_providers(monkeypatch):
    with pytest.raises(ValueError, match="revision is required"):
        build_registry(settings(monkeypatch, {"MEDX_GATEWAY_QWEN_BASE_URL": "http://q/v1",
                                              "MEDX_GATEWAY_QWEN_MODEL": "m"}))
    with pytest.raises(ValueError, match="revision"):
        ProviderConfig(name="a", kind=ProviderKind.OWN_MODEL, base_url="http://a", model="m")


def test_unconfigured_providers_are_left_out(monkeypatch):
    reg = build_registry(settings(monkeypatch, OWN_ENV))
    assert QWEN in reg and GEMMA not in reg
    with pytest.raises(ProviderNotFound):
        reg.get(GEMMA)


def test_bad_providers_file_stops_the_gateway(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="providers file"):
        build_registry(settings(monkeypatch, providers_file=str(tmp_path / "missing.json")))
    dup = {"name": "a", "kind": "own_model", "base_url": "http://a/v1", "model": "m", "revision": "r"}
    with pytest.raises(ValueError, match="duplicate"):
        build_registry(settings(monkeypatch, providers_file=providers_file(tmp_path, dup, dup)))
    with pytest.raises(ValueError):
        build_registry(settings(monkeypatch, providers_file=providers_file(tmp_path, {**dup, "api_key": "inline"})))


EXT_ENV = {"MEDX_GATEWAY_EXTERNAL_NAME": "external:gpt", "MEDX_GATEWAY_EXTERNAL_BASE_URL": "https://api.example.test/v1",
           "MEDX_GATEWAY_EXTERNAL_MODEL": "gpt-x", "MEDX_GATEWAY_EXTERNAL_API_KEY": "k",
           "MEDX_GATEWAY_EXTERNAL_REVISION": "gpt-x-2026-11"}


def test_external_provider_needs_the_allowlist(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="allowlist"):
        build_registry(settings(monkeypatch, EXT_ENV))
    with pytest.raises(ValueError, match="allowlist"):
        build_registry(settings(monkeypatch, EXT_ENV, external_allowlist="https://other.example.test/v1"))
    reg = build_registry(settings(monkeypatch, EXT_ENV,
                                  external_allowlist="https://other.example.test, https://api.example.test/v1"))
    p = reg.get("external:gpt")
    assert p.kind is ProviderKind.EXTERNAL_MODEL and p.adapter is AdapterKind.EXTERNAL
    assert p.extra_body == {}  # vLLM-only switches are not sent to external APIs
    assert NodeTask(kind=NodeKind.READER_CXR) not in p.tasks and p.modalities == {Modality.TEXT}
    vision = providers_file(tmp_path, {"name": "external:vision", "kind": "external_model",
                                       "base_url": "https://api.example.test/v1", "model": "v", "revision": "v1",
                                       "modalities": ["text", "image_2d"]})
    img = build_registry(settings(monkeypatch, providers_file=vision, external_allowlist="https://api.example.test/v1"))
    assert NodeTask(kind=NodeKind.READER_CXR) in img.get("external:vision").tasks


def test_allowlist_env_var_is_comma_separated(monkeypatch):
    monkeypatch.setenv("MEDX_GATEWAY_EXTERNAL_ALLOWLIST", "https://a.test/v1, https://b.test")
    assert settings().external_allowlist == ["https://a.test/v1", "https://b.test"]


def test_base_url_allowed_matches_origin_and_path_prefix():
    allow = ["https://api.example.test/v1"]
    assert base_url_allowed("https://api.example.test/v1", allow)
    assert base_url_allowed("https://api.example.test/v1/", allow)
    assert base_url_allowed("https://api.example.test/v1/deployments/x", allow)
    assert not base_url_allowed("https://api.example.test/v10", allow)
    assert not base_url_allowed("http://api.example.test/v1", allow)  # scheme
    assert not base_url_allowed("https://api.example.test:8443/v1", allow)  # port
    assert not base_url_allowed("https://api.example.test.evil.test/v1", allow)
    assert not base_url_allowed("https://evil.test/v1?x=https://api.example.test/v1", allow)
    assert not base_url_allowed(None, allow) and not base_url_allowed("https://api.example.test/v1", [])


SPEC_ENV = {"MEDX_GATEWAY_SPECIALIST_URL": "http://cxr.local/v1/read", "MEDX_GATEWAY_SPECIALIST_REVISION": "cxr-r3"}


def test_specialist_provider_from_settings(monkeypatch):
    with pytest.raises(ValueError, match="revision is required"):
        build_registry(settings(monkeypatch, {"MEDX_GATEWAY_SPECIALIST_URL": "http://cxr.local/v1/read"}))
    reg = build_registry(settings(monkeypatch, {**SPEC_ENV, "MEDX_GATEWAY_SPECIALIST_MODEL": "densenet-cxr"}))
    p = reg.get("specialist:cxr")
    assert p.kind is ProviderKind.SPECIALIST_MODEL and p.adapter is AdapterKind.SPECIALIST
    assert p.tasks == tasks("reader_cxr") and p.modalities == {Modality.IMAGE_2D}


def test_list_providers_for_the_compiler(monkeypatch):
    reg = build_registry(settings(monkeypatch, {**OWN_ENV, **SPEC_ENV}))
    infos = {i.name: i for i in list_providers(reg)}
    q = infos[QWEN]
    assert q.kind is ProviderKind.OWN_MODEL and q.adapter is AdapterKind.VLLM and q.revision == "qwen-r1"
    assert q.tasks == sorted(q.tasks) and "reasoning:department" in q.tasks and q.modalities == [Modality.TEXT]
    assert q.supports(NodeKind.REASONING, ReasoningTask.CARE) and not q.supports(NodeKind.READER_CXR)
    ref = q.ref({"temperature": 0.0})
    assert ref.name == QWEN and ref.model_version == "qwen-r1" and ref.deterministic
    # The effective params (registry defaults + prompt revision) are pinned, so they reach the CacheKey.
    from medx_gateway.node_io import PROMPT_VERSION
    assert q.params["prompt_version"] == PROMPT_VERSION and "max_tokens" in q.params
    assert q.ref().params == q.params and q.ref({"max_tokens": 64}).params["max_tokens"] == 64
    assert "prompt_version" not in infos["specialist:cxr"].params
    assert infos["specialist:cxr"].tasks == ["reader_cxr"] and infos["specialist:cxr"].modalities == [Modality.IMAGE_2D]


def test_keys_never_show_in_repr(monkeypatch):
    s = settings(monkeypatch, {**OWN_ENV, "MEDX_GATEWAY_QWEN_API_KEY": "super-secret-key"})
    assert "super-secret-key" not in repr(s)
    assert "super-secret-key" not in repr(build_registry(s).get(QWEN))


def test_register_rejects_duplicates_and_incomplete_llm_providers():
    p = ProviderConfig(name="a", kind=ProviderKind.OWN_MODEL, base_url="http://a", model="m", revision="r")
    reg = ProviderRegistry([p])
    with pytest.raises(ValueError, match="already registered"):
        reg.register(p)
    with pytest.raises(ValueError, match="needs base_url and model"):
        reg.register(ProviderConfig(name="b", kind=ProviderKind.EXTERNAL_MODEL, revision="r"))


@pytest.mark.parametrize(("kind", "task_names", "modalities", "match"), [
    (ProviderKind.RULES, ["reasoning:department"], {Modality.TEXT}, "cannot serve"),
    (ProviderKind.SPECIALIST_MODEL, ["reader_text"], {Modality.TEXT}, "cannot serve"),
    (ProviderKind.OWN_MODEL, ["reader_cxr"], {Modality.TEXT}, "ImageTokens"),  # no image input: Encoder path
    (ProviderKind.SPECIALIST_MODEL, ["reader_ct_mri"], {Modality.IMAGE_2D}, "3D volumes"),
    (ProviderKind.SPECIALIST_MODEL, ["reader_cxr"], {Modality.TEXT}, "image_2d"),
    (ProviderKind.SPECIALIST_MODEL, ["reader_cxr"], {Modality.IMAGE_2D, Modality.VOLUME_3D}, "not supported yet"),
])
def test_register_checks_tasks_and_modalities(kind, task_names, modalities, match):
    cfg = ProviderConfig(name="x", kind=kind, revision="r", base_url="http://x/v1", model="m",
                         tasks=tasks(*task_names), modalities=frozenset(modalities))
    with pytest.raises(ValueError, match=match):
        ProviderRegistry([cfg])


def test_human_providers_are_not_dispatchable():
    with pytest.raises(ValueError, match="does not dispatch"):
        ProviderRegistry([ProviderConfig(name="nurse", kind=ProviderKind.HUMAN, revision="r")])


def test_node_task_string_form():
    assert str(NodeTask.parse("reasoning:care")) == "reasoning:care"
    assert NodeTask.parse("reader_text") == NodeTask(kind=NodeKind.READER_TEXT)
    with pytest.raises(ValueError):
        NodeTask(kind=NodeKind.REASONING)
    with pytest.raises(ValueError):
        NodeTask.parse("reader_text:care")
