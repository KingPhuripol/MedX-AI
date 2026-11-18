import pytest
from medx_contracts.nodes import NodeKind, ProviderKind, ReasoningTask

from medx_gateway.config import GatewaySettings
from medx_gateway.registry import (
    GEMMA,
    QWEN,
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

OWN_SETTINGS = {"qwen_base_url": "http://q/v1", "qwen_model": "m", "qwen_revision": "qwen-r1"}


def settings(**kw) -> GatewaySettings:
    return GatewaySettings(_env_file=None, **kw)


def test_build_registry_from_settings():
    reg = build_registry(settings(
        qwen_base_url="http://q/v1", qwen_api_key="k1", qwen_model="Qwen/Qwen3.5-9B", qwen_revision="qwen-2026-11-17",
        gemma_base_url="http://g/v1", gemma_api_key="k2", gemma_model="google/gemma-4-12B-it",
        gemma_revision="gemma-2026-11-17", user_agent="medx-test/1.0",
    ))
    qwen = reg.get(QWEN)
    assert qwen.kind is ProviderKind.OWN_MODEL and qwen.adapter is AdapterKind.VLLM
    assert qwen.model == "Qwen/Qwen3.5-9B" and qwen.revision == "qwen-2026-11-17"
    assert qwen.headers == {"User-Agent": "medx-test/1.0"}
    assert qwen.extra_body == {"chat_template_kwargs": {"enable_thinking": False}}
    assert NodeTask(kind=NodeKind.REASONING, task=ReasoningTask.DEPARTMENT) in qwen.tasks
    assert qwen.modalities == {Modality.TEXT}
    assert reg.get(GEMMA).base_url == "http://g/v1"
    assert reg.names() == [GEMMA, QWEN]  # rules are registered with their handler, not from settings


def test_revision_is_required_for_configured_providers():
    with pytest.raises(ValueError, match="MEDX_GATEWAY_QWEN_REVISION"):
        build_registry(settings(qwen_base_url="http://q/v1", qwen_model="m"))
    with pytest.raises(ValueError, match="revision"):
        ProviderConfig(name="a", kind=ProviderKind.OWN_MODEL, base_url="http://a", model="m")


def test_unconfigured_providers_are_left_out():
    reg = build_registry(settings(**OWN_SETTINGS))
    assert QWEN in reg and GEMMA not in reg
    with pytest.raises(ProviderNotFound):
        reg.get(GEMMA)


def test_external_provider_needs_the_allowlist():
    ext = {"external_name": "external:gpt", "external_base_url": "https://api.example.test/v1",
           "external_model": "gpt-x", "external_api_key": "k", "external_revision": "gpt-x-2026-11"}
    with pytest.raises(ValueError, match="allowlist"):
        build_registry(settings(**ext))
    with pytest.raises(ValueError, match="allowlist"):
        build_registry(settings(**ext, external_allowlist="https://other.example.test/v1"))
    reg = build_registry(settings(**ext, external_allowlist="https://other.example.test, https://api.example.test/v1"))
    p = reg.get("external:gpt")
    assert p.kind is ProviderKind.EXTERNAL_MODEL and p.adapter is AdapterKind.EXTERNAL
    assert p.extra_body == {}  # vLLM-only switches are not sent to external APIs
    assert NodeTask(kind=NodeKind.READER_CXR) not in p.tasks and p.modalities == {Modality.TEXT}
    img = build_registry(settings(**ext, external_allowlist="https://api.example.test/v1", external_image_input=True))
    assert NodeTask(kind=NodeKind.READER_CXR) in img.get("external:gpt").tasks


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


def test_specialist_provider_from_settings():
    with pytest.raises(ValueError, match="SPECIALIST_REVISION"):
        build_registry(settings(specialist_url="http://cxr.local/v1/read"))
    reg = build_registry(settings(specialist_url="http://cxr.local/v1/read", specialist_revision="cxr-r3",
                                  specialist_model="densenet-cxr"))
    p = reg.get("specialist:cxr")
    assert p.kind is ProviderKind.SPECIALIST_MODEL and p.adapter is AdapterKind.SPECIALIST
    assert p.tasks == tasks("reader_cxr") and p.modalities == {Modality.IMAGE_2D}


def test_list_providers_for_the_compiler():
    reg = build_registry(settings(**OWN_SETTINGS, specialist_url="http://cxr.local/v1/read",
                                  specialist_revision="cxr-r3"))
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


def test_keys_never_show_in_repr():
    s = settings(qwen_base_url="http://q/v1", qwen_api_key="super-secret-key", qwen_model="m", qwen_revision="r")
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
    (ProviderKind.OWN_MODEL, ["reader_cxr"], {Modality.IMAGE_2D}, "ImageTokens"),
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
