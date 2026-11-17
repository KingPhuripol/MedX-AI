"""Provider registry: maps a ProviderRef.name to how the Gateway reaches that Provider.

The registry, not the caller, says what kind a Provider is. The data-policy guard uses
the registry's kind, so a ProviderRef that claims `own_model` for an external endpoint
can't slip local_only data past the guard.
"""

from __future__ import annotations

from typing import Any

from medx_contracts.nodes import ProviderKind
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from .config import GatewaySettings

QWEN = "qwen3.5-9b"
GEMMA = "gemma-4-12b"

LLM_KINDS = frozenset({ProviderKind.OWN_MODEL, ProviderKind.EXTERNAL_MODEL})
"""Kinds the Gateway calls over the OpenAI-compatible chat API."""

SAMPLING_KEYS = frozenset({"temperature", "top_p", "max_tokens", "seed", "stop", "presence_penalty", "frequency_penalty"})
"""ProviderRef.params keys that are sent to the model. Other keys (prompt id, output_language, ...)
only go into the call log and the CacheKey."""

# vLLM chat-template switch: the PoC models answer directly, without a thinking block.
NO_THINKING = {"chat_template_kwargs": {"enable_thinking": False}}


class ProviderNotFound(KeyError):
    pass


class ProviderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    kind: ProviderKind
    base_url: str | None = None
    api_key: SecretStr | None = None
    model: str | None = Field(default=None, description="Model id sent in the request; logged as the model version.")
    params: dict[str, Any] = Field(default_factory=dict, description="Default sampling params (SAMPLING_KEYS).")
    extra_body: dict[str, Any] = Field(default_factory=dict, description="Provider-specific request fields.")
    headers: dict[str, str] = Field(default_factory=dict)
    timeout_s: float = 60.0
    max_concurrency: int = Field(default=4, ge=1)

    @property
    def is_llm(self) -> bool:
        return self.kind in LLM_KINDS

    def check_usable(self) -> None:
        if self.is_llm and not (self.base_url and self.model):
            raise ValueError(f"provider {self.name!r} needs base_url and model")


class ProviderRegistry:
    def __init__(self, providers: list[ProviderConfig] | None = None) -> None:
        self._providers: dict[str, ProviderConfig] = {}
        for p in providers or []:
            self.register(p)

    def register(self, provider: ProviderConfig) -> None:
        provider.check_usable()
        if provider.name in self._providers:
            raise ValueError(f"provider {provider.name!r} is already registered")
        self._providers[provider.name] = provider

    def get(self, name: str) -> ProviderConfig:
        try:
            return self._providers[name]
        except KeyError:
            raise ProviderNotFound(f"no provider named {name!r}; known: {sorted(self._providers)}") from None

    def names(self) -> list[str]:
        return sorted(self._providers)

    def __contains__(self, name: object) -> bool:
        return name in self._providers

    def __len__(self) -> int:
        return len(self._providers)


def build_registry(settings: GatewaySettings | None = None) -> ProviderRegistry:
    """Registry from MEDX_GATEWAY_* settings. A Provider is added only when its URL and model are set."""
    s = settings or GatewaySettings()
    headers = {"User-Agent": s.user_agent} if s.user_agent else {}
    common = {
        "headers": headers,
        "timeout_s": s.timeout_s,
        "max_concurrency": s.max_concurrency,
        "params": {"temperature": 0.0, "max_tokens": s.max_tokens},
    }
    providers: list[ProviderConfig] = []
    own = [(QWEN, s.qwen_base_url, s.qwen_api_key, s.qwen_model), (GEMMA, s.gemma_base_url, s.gemma_api_key, s.gemma_model)]
    for name, url, key, model in own:
        if url and model:
            providers.append(ProviderConfig(name=name, kind=ProviderKind.OWN_MODEL, base_url=url, api_key=key,
                                            model=model, extra_body=NO_THINKING, **common))
    if s.external_base_url and s.external_model:
        providers.append(ProviderConfig(name=s.external_name, kind=ProviderKind.EXTERNAL_MODEL,
                                        base_url=s.external_base_url, api_key=s.external_api_key,
                                        model=s.external_model, **common))
    # Rules run in-process (Red-flag, rules:vitals, rules:pharma). Listed so a ProviderRef resolves;
    # the Gateway refuses to send them over HTTP. The rule engines themselves are not part of this PoC.
    for name in ("rules:redflag", "rules:vitals", "rules:pharma"):
        providers.append(ProviderConfig(name=name, kind=ProviderKind.RULES))
    return ProviderRegistry(providers)
