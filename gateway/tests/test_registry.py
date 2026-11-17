import pytest
from medx_contracts.nodes import ProviderKind

from medx_gateway.config import GatewaySettings
from medx_gateway.registry import GEMMA, QWEN, ProviderConfig, ProviderNotFound, ProviderRegistry, build_registry


def settings(**kw) -> GatewaySettings:
    return GatewaySettings(_env_file=None, **kw)


def test_build_registry_from_settings():
    reg = build_registry(settings(
        qwen_base_url="http://q/v1", qwen_api_key="k1", qwen_model="Qwen/Qwen3.5-9B",
        gemma_base_url="http://g/v1", gemma_api_key="k2", gemma_model="google/gemma-4-12B-it",
        user_agent="medx-test/1.0",
    ))
    qwen = reg.get(QWEN)
    assert qwen.kind is ProviderKind.OWN_MODEL
    assert qwen.model == "Qwen/Qwen3.5-9B"
    assert qwen.headers == {"User-Agent": "medx-test/1.0"}
    assert qwen.extra_body == {"chat_template_kwargs": {"enable_thinking": False}}
    assert reg.get(GEMMA).base_url == "http://g/v1"
    assert reg.get("rules:redflag").kind is ProviderKind.RULES
    assert not any(reg.get(n).kind is ProviderKind.EXTERNAL_MODEL for n in reg.names())


def test_unconfigured_providers_are_left_out():
    reg = build_registry(settings(qwen_base_url="http://q/v1", qwen_model="m"))
    assert QWEN in reg and GEMMA not in reg
    with pytest.raises(ProviderNotFound):
        reg.get(GEMMA)


def test_external_provider_is_added_when_configured():
    reg = build_registry(settings(external_name="external:gpt", external_base_url="http://x/v1",
                                  external_model="gpt-x", external_api_key="k"))
    ext = reg.get("external:gpt")
    assert ext.kind is ProviderKind.EXTERNAL_MODEL
    assert ext.extra_body == {}  # vLLM-only switches are not sent to external APIs


def test_keys_never_show_in_repr():
    s = settings(qwen_base_url="http://q/v1", qwen_api_key="super-secret-key", qwen_model="m")
    assert "super-secret-key" not in repr(s)
    assert "super-secret-key" not in repr(build_registry(s).get(QWEN))


def test_register_rejects_duplicates_and_incomplete_llm_providers():
    p = ProviderConfig(name="a", kind=ProviderKind.OWN_MODEL, base_url="http://a", model="m")
    reg = ProviderRegistry([p])
    with pytest.raises(ValueError, match="already registered"):
        reg.register(p)
    with pytest.raises(ValueError, match="needs base_url and model"):
        reg.register(ProviderConfig(name="b", kind=ProviderKind.EXTERNAL_MODEL))
