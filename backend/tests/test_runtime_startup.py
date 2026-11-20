"""build_runtime fails loud: no silent fallback to rules only (no database needed)."""

import pytest
from medx_contracts.nodes import ProviderKind
from medx_gateway import ProviderRegistry
from medx_gateway.registry import ProviderConfig, tasks

from medx_backend.config import Settings
from medx_backend.runtime import gateway as runtime_gateway
from medx_backend.runtime.runner import build_runtime

LIVEKIT = {"livekit_url": "ws://lk", "livekit_api_key": "k", "livekit_api_secret": "s" * 32}


def settings(environment: str = "staging", **kw) -> Settings:
    extra = {} if environment == "dev" else {"jwt_secret": "x" * 40, **LIVEKIT}
    return Settings(_env_file=None, environment=environment, **extra, **kw)


def own_model() -> ProviderConfig:
    return ProviderConfig(name="own", kind=ProviderKind.OWN_MODEL, base_url="http://vllm/v1", model="m",
                          revision="r1", tasks=tasks("reader_text", "reasoning:department", "reasoning:care"))


def gateway_with(*providers, fail: Exception | None = None):
    def build(sessionmaker, s3, settings=None, **kw):
        if fail is not None:
            raise fail
        gw = runtime_gateway.Gateway(ProviderRegistry(list(providers)), runtime_gateway.PostgresCallSink(sessionmaker))
        runtime_gateway.register_rules(gw)
        return gw
    return build


def test_a_gateway_that_cant_be_built_stops_startup(monkeypatch):
    monkeypatch.setattr(runtime_gateway, "build_gateway", gateway_with(fail=ValueError("bad providers file")))
    with pytest.raises(ValueError, match="bad providers file"):
        build_runtime(settings(), None, None)


def test_no_model_provider_stops_startup_outside_dev(monkeypatch):
    monkeypatch.setattr(runtime_gateway, "build_gateway", gateway_with())
    with pytest.raises(RuntimeError, match="MEDX_RUNTIME_RULES_ONLY"):
        build_runtime(settings(), None, None)


def test_dev_without_models_starts_with_a_warning(monkeypatch, caplog):
    monkeypatch.setattr(runtime_gateway, "build_gateway", gateway_with())
    runtime = build_runtime(settings("dev"), None, None)
    assert runtime.mode == "missing_models"
    assert "no model Provider serves" in caplog.text


def test_rules_only_is_explicit(monkeypatch):
    monkeypatch.setattr(runtime_gateway, "build_gateway", gateway_with(fail=AssertionError("not called")))
    assert build_runtime(settings(runtime_rules_only=True), None, None).mode == "rules_only"


def test_a_served_model_runs_with_models(monkeypatch):
    monkeypatch.setattr(runtime_gateway, "build_gateway", gateway_with(own_model()))
    runtime = build_runtime(settings(), None, None)
    assert runtime.mode == "models"
    assert runtime.profile.defaults["reader_text"].name == "own"
