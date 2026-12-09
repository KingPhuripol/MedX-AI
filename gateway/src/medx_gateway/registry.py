"""Provider registry (Sem1 R71): maps a ProviderRef.name to how the Gateway reaches that Provider,
what it can do and which revision it serves.

The registry, not the caller, says what kind a Provider is. The data-policy guard uses the
registry's kind, so a ProviderRef that claims `own_model` for an external endpoint can't slip
local_only data past the guard. A ProviderRef's `model_version` must equal the registry's
`revision`; a mismatch is refused, never substituted.

`list_providers()` is what the Compiler reads to choose and pin Providers.
"""

from __future__ import annotations

import json
import re
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx
from medx_contracts.common import TypeName
from medx_contracts.graph import ProviderRef
from medx_contracts.nodes import IMAGE_INPUT_PARAM, NODE_LIBRARY, NodeKind, ProviderKind, ReasoningTask
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from .config import GatewaySettings, env_values

LLM_KINDS = frozenset({ProviderKind.OWN_MODEL, ProviderKind.EXTERNAL_MODEL})
"""Kinds the Gateway calls over the OpenAI-compatible chat API."""

SAMPLING_KEYS = frozenset({"temperature", "top_p", "max_tokens", "seed", "stop", "presence_penalty", "frequency_penalty"})
"""ProviderRef.params keys that are sent to the model. Other keys (prompt_version, extra_body, ...) are pinned by
the ref and go into the CacheKey; the call log keeps only an allowlisted, safe subset (calllog.safe_params)."""

# vLLM chat-template switch for models with a thinking mode (e.g. Qwen3.5, Gemma 4): answer directly.
# Set per Provider in the providers file (`extra_body`); kept here for tests and examples.
NO_THINKING = {"chat_template_kwargs": {"enable_thinking": False}}


class ProviderNotFound(KeyError):
    pass


class AdapterKind(StrEnum):
    VLLM = "vllm"
    """OpenAI-compatible chat API on the team's vLLM server (own_model)."""
    EXTERNAL = "external"
    """OpenAI-compatible external API on an allowlisted base URL (external_model)."""
    SPECIALIST = "specialist"
    """Team-hosted HTTP JSON model that returns Findings (specialist_model)."""
    RULES = "rules"
    """In-process Python handler registered by name; no network (rules)."""


ADAPTER_FOR_KIND: dict[ProviderKind, AdapterKind] = {
    ProviderKind.OWN_MODEL: AdapterKind.VLLM,
    ProviderKind.EXTERNAL_MODEL: AdapterKind.EXTERNAL,
    ProviderKind.SPECIALIST_MODEL: AdapterKind.SPECIALIST,
    ProviderKind.RULES: AdapterKind.RULES,
}


class Modality(StrEnum):
    TEXT = "text"
    """Structured items and upstream outputs, rendered as text."""
    IMAGE_2D = "image_2d"
    """CXR as PNG / JPEG bytes."""
    VOLUME_3D = "volume_3d"
    """CT / MRI volumes. Not supported yet: refused at registration and dispatch."""
    IMAGE_TOKENS = "image_tokens"
    """Own-encoder embeddings. Not supported yet: refused at registration and dispatch."""


SUPPORTED_MODALITIES = frozenset({Modality.TEXT, Modality.IMAGE_2D})

MODALITY_OF_TYPE: dict[TypeName, Modality] = {
    TypeName.CXR_IMAGE: Modality.IMAGE_2D,
    TypeName.CT_VOLUME: Modality.VOLUME_3D,
    TypeName.MRI_VOLUME: Modality.VOLUME_3D,
    TypeName.IMAGE_TOKENS: Modality.IMAGE_TOKENS,
}


def modality_of(type_name: TypeName) -> Modality:
    return MODALITY_OF_TYPE.get(TypeName(type_name), Modality.TEXT)


class NodeTask(BaseModel):
    """One thing a Provider can do: a node kind, plus the task for Reasoning. String form `reasoning:department`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: NodeKind
    task: ReasoningTask | None = None

    @model_validator(mode="after")
    def _task_only_for_reasoning(self) -> NodeTask:
        if (self.kind is NodeKind.REASONING) != (self.task is not None):
            raise ValueError("a reasoning task needs `task`; other kinds must not have one")
        return self

    @classmethod
    def parse(cls, value: str | NodeTask) -> NodeTask:
        if isinstance(value, NodeTask):
            return value
        kind, _, task = value.partition(":")
        return cls(kind=NodeKind(kind), task=ReasoningTask(task) if task else None)

    def __str__(self) -> str:
        return f"{self.kind.value}:{self.task.value}" if self.task else self.kind.value


def tasks(*names: str) -> frozenset[NodeTask]:
    return frozenset(NodeTask.parse(n) for n in names)


LLM_TEXT_TASKS = tasks("reader_text", "reader_vitals_labs", "pharma_agent", "reasoning:department", "reasoning:care")
EXTERNAL_TEXT_TASKS = tasks("reader_text", "reasoning:department", "reasoning:care")
IMAGE_READER_TASKS = tasks("reader_cxr", "reader_ct_mri")


class ProviderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    kind: ProviderKind
    revision: str = Field(min_length=1, description="Weights / rule-set version the team sets. Pinned by ProviderRef.model_version.")
    tasks: frozenset[NodeTask] = Field(default_factory=frozenset, description="Node kinds (and Reasoning tasks) it serves.")
    modalities: frozenset[Modality] = Field(default=frozenset({Modality.TEXT}), description="Input modalities it takes.")
    base_url: str | None = Field(default=None, description="OpenAI-compatible base URL, or the specialist's full URL.")
    api_key: SecretStr | None = None
    model: str | None = Field(default=None, description="Model id sent in the request.")
    params: dict[str, Any] = Field(default_factory=dict, description="Default sampling params (SAMPLING_KEYS).")
    extra_body: dict[str, Any] = Field(default_factory=dict, description="Provider-specific request fields.")
    headers: dict[str, str] = Field(default_factory=dict)
    timeout_s: float = 60.0
    max_concurrency: int = Field(default=4, ge=1)

    @property
    def is_llm(self) -> bool:
        return self.kind in LLM_KINDS

    @property
    def adapter(self) -> AdapterKind | None:
        """None for kinds the Gateway never dispatches (human)."""
        return ADAPTER_FOR_KIND.get(self.kind)

    @property
    def deterministic(self) -> bool:
        return self.kind is not ProviderKind.EXTERNAL_MODEL

    def check_usable(self) -> None:
        if self.base_url and urlsplit(self.base_url).scheme not in ("http", "https"):
            raise ValueError(f"provider {self.name!r}: base URL must be http or https")
        if self.adapter is None:
            raise ValueError(f"provider {self.name!r} is {self.kind}; the Gateway does not dispatch it")
        if self.is_llm and not (self.base_url and self.model):
            raise ValueError(f"provider {self.name!r} needs base_url and model")
        if self.kind is ProviderKind.SPECIALIST_MODEL and not self.base_url:
            raise ValueError(f"provider {self.name!r} needs base_url (the specialist's URL)")
        unsupported = self.modalities - SUPPORTED_MODALITIES
        if unsupported:
            raise ValueError(f"provider {self.name!r}: modalities {sorted(unsupported)} are not supported yet")
        for t in self.tasks:
            if self.kind not in NODE_LIBRARY[t.kind].providers:
                raise ValueError(f"provider {self.name!r}: {self.kind} cannot serve {t} (Node Library)")
            if t in IMAGE_READER_TASKS:
                if t.kind is NodeKind.READER_CT_MRI:
                    raise ValueError(f"provider {self.name!r}: {t} needs 3D volumes, which are not supported yet")
                if Modality.IMAGE_2D not in self.modalities:
                    if self.kind is ProviderKind.OWN_MODEL:  # without image input it would be the Encoder path
                        raise ValueError(f"provider {self.name!r}: {t} on the own model outputs ImageTokens, "
                                         "which the Gateway does not serve yet (declare image_2d input to read "
                                         "the image into Findings instead)")
                    raise ValueError(f"provider {self.name!r}: {t} needs the image_2d modality")


class ProviderInfo(BaseModel):
    """What the Compiler sees for one Provider."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    kind: ProviderKind
    adapter: AdapterKind
    revision: str
    model: str | None
    tasks: list[str]
    """Sorted string forms, e.g. ['reader_text', 'reasoning:department']."""
    modalities: list[Modality]
    deterministic: bool
    params: dict[str, Any] = Field(default_factory=dict)
    """The effective call params: registry defaults (e.g. temperature, max_tokens), plus the prompt revision
    (`prompt_version`) for chat adapters and the Provider's `extra_body` (e.g. enable_thinking) when it has one.
    ref() copies them into the ProviderRef, so they are part of the CacheKey and a change to any gives a new key
    instead of reusing an old output. The Gateway refuses a ref whose pinned prompt_version or extra_body differs
    from what it would run (RevisionMismatchError)."""

    def supports(self, kind: NodeKind, task: ReasoningTask | None = None) -> bool:
        return str(NodeTask(kind=kind, task=task)) in self.tasks

    def ref(self, params: dict[str, Any] | None = None) -> ProviderRef:
        """A ProviderRef pinned to this revision and to the effective params, for a compiled graph.
        `params` are added on top of the effective ones."""
        return ProviderRef(kind=self.kind, name=self.name, model_version=self.revision,
                           params={**self.params, **(params or {})}, deterministic=self.deterministic)


def _origin_and_path(url: str) -> tuple[str, str, int | None, str]:
    u = httpx.URL(url)
    return u.scheme, u.host, u.port, u.path.rstrip("/")


_ENCODED_TRICKS = ("%2e", "%2f", "%5c")


def _path_is_plain(url: str) -> bool:
    """False when the path holds dot segments (literal or percent-encoded), encoded slashes or backslashes.

    These can make a URL that matches an allowlisted prefix resolve somewhere else (on the server or a proxy).
    """
    try:
        raw = urlsplit(url).path
    except ValueError:
        return False
    low = raw.lower()
    if "\\" in raw or any(t in low for t in _ENCODED_TRICKS):
        return False
    return not any(seg in (".", "..") for seg in unquote(raw).split("/"))


def base_url_allowed(url: str | None, allowlist: list[str] | tuple[str, ...] | frozenset[str]) -> bool:
    """Same scheme, host and port as an allowlisted URL, and a path at or under its path.

    A URL whose path holds dot segments (`..`, `%2e`) or encoded slashes never matches.
    """
    if not url or not _path_is_plain(url):
        return False
    try:
        scheme, host, port, path = _origin_and_path(url)
    except (httpx.InvalidURL, TypeError, ValueError):
        return False
    for entry in allowlist:
        if not _path_is_plain(entry):
            continue
        try:
            a_scheme, a_host, a_port, a_path = _origin_and_path(entry)
        except (httpx.InvalidURL, TypeError, ValueError):
            continue
        if (scheme, host, port) == (a_scheme, a_host, a_port) and (path == a_path or path.startswith(a_path + "/")):
            return True
    return False


class ProviderRegistry:
    def __init__(self, providers: list[ProviderConfig] | None = None, *,
                 external_allowlist: list[str] | tuple[str, ...] = (),
                 local_only_allowlist: list[str] | tuple[str, ...] = ()) -> None:
        self.external_allowlist: tuple[str, ...] = tuple(external_allowlist)
        self.local_only_allowlist: tuple[str, ...] = tuple(local_only_allowlist)
        """Base URLs of machines the team controls. Only a network Provider whose base URL matches may get
        local_only data; empty means none may (fail closed). Rules Providers are in-process and exempt."""
        self._providers: dict[str, ProviderConfig] = {}
        for p in providers or []:
            self.register(p)

    def register(self, provider: ProviderConfig) -> None:
        provider.check_usable()
        if provider.kind is ProviderKind.EXTERNAL_MODEL and not base_url_allowed(provider.base_url,
                                                                                 self.external_allowlist):
            raise ValueError(f"provider {provider.name!r}: base URL is not on the external allowlist "
                             "(MEDX_GATEWAY_EXTERNAL_ALLOWLIST)")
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

    def list_providers(self) -> list[ProviderInfo]:
        return [_info(self._providers[n]) for n in self.names()]

    def __contains__(self, name: object) -> bool:
        return name in self._providers

    def __len__(self) -> int:
        return len(self._providers)


def _info(p: ProviderConfig) -> ProviderInfo:
    assert p.adapter is not None
    from .node_io import PROMPT_VERSION  # node_io doesn't import registry; kept local to make that obvious

    params = dict(p.params)
    if p.adapter in (AdapterKind.VLLM, AdapterKind.EXTERNAL):
        params["prompt_version"] = PROMPT_VERSION
    if p.extra_body:
        params["extra_body"] = p.extra_body
    if p.kind is ProviderKind.OWN_MODEL and Modality.IMAGE_2D in p.modalities:
        params[IMAGE_INPUT_PARAM] = True  # the Compiler then plans Findings, not ImageTokens, for Reader: CXR
    return ProviderInfo(name=p.name, kind=p.kind, adapter=p.adapter, revision=p.revision, model=p.model,
                        tasks=sorted(str(t) for t in p.tasks), modalities=sorted(p.modalities),
                        deterministic=p.deterministic, params=params)


def list_providers(source: ProviderRegistry | Any) -> list[ProviderInfo]:
    """Providers with kind, adapter, tasks, modalities and revision. Accepts a registry or a Gateway."""
    registry = source if isinstance(source, ProviderRegistry) else source.registry
    return registry.list_providers()


_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def _substitute(value: Any, env: dict[str, str]) -> Any:
    """`${VAR}` and `${VAR:-default}` in strings (recursively in lists and dicts)."""
    if isinstance(value, str):
        return _VAR.sub(lambda m: env.get(m.group(1)) or (m.group(2) or ""), value)
    if isinstance(value, list):
        return [_substitute(v, env) for v in value]
    if isinstance(value, dict):
        return {k: _substitute(v, env) for k, v in value.items()}
    return value


class ProviderEntry(BaseModel):
    """One entry of the providers file. Defaults by kind: own_model serves the text tasks
    (LLM_TEXT_TASKS, plus reader_cxr if it lists image_2d: it then reads the image into Findings),
    external_model the external text tasks (plus reader_cxr if it lists image_2d),
    specialist_model reader_cxr with image_2d."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    kind: ProviderKind
    base_url: str = ""
    """Empty after substitution: the Provider is not configured here and is skipped."""
    model: str | None = None
    revision: str = ""
    """The weights / adapter / version string the team sets; required when base_url is set. Change it
    whenever the served model, LoRA adapter or rule set changes, or old cached outputs are reused."""
    api_key_env: str | None = None
    """Name of the variable holding the key (never the key itself)."""
    tasks: list[str] | None = None
    modalities: list[Modality] | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    """Sampling overrides (SAMPLING_KEYS), e.g. temperature."""
    extra_body: dict[str, Any] = Field(default_factory=dict)
    timeout_s: float | None = None
    max_concurrency: int | None = Field(default=None, ge=1)


def _entry_config(e: ProviderEntry, s: GatewaySettings, env: dict[str, str]) -> ProviderConfig:
    if not e.revision:
        raise ValueError(f"provider {e.name!r}: revision is required when base_url is set (the weights / version "
                         "string the team sets)")
    modalities = frozenset(e.modalities) if e.modalities is not None else (
        frozenset({Modality.IMAGE_2D}) if e.kind is ProviderKind.SPECIALIST_MODEL else frozenset({Modality.TEXT}))
    if e.tasks is not None:
        served = tasks(*e.tasks)
    elif e.kind is ProviderKind.OWN_MODEL:
        served = LLM_TEXT_TASKS | (tasks("reader_cxr") if Modality.IMAGE_2D in modalities else frozenset())
    elif e.kind is ProviderKind.EXTERNAL_MODEL:
        served = EXTERNAL_TEXT_TASKS | (tasks("reader_cxr") if Modality.IMAGE_2D in modalities else frozenset())
    else:
        served = tasks("reader_cxr")
    key = env.get(e.api_key_env) if e.api_key_env else None
    if e.kind in LLM_KINDS:
        params = {"temperature": 0.0, "max_tokens": s.max_tokens, **e.params}
    else:
        params = dict(e.params)
    return ProviderConfig(
        name=e.name, kind=e.kind, revision=e.revision, tasks=served, modalities=modalities, base_url=e.base_url,
        api_key=SecretStr(key) if key else None, model=e.model or None, params=params, extra_body=e.extra_body,
        headers={"User-Agent": s.user_agent} if s.user_agent else {},
        timeout_s=e.timeout_s or s.timeout_s, max_concurrency=e.max_concurrency or s.max_concurrency,
    )


def load_providers(settings: GatewaySettings | None = None) -> list[ProviderConfig]:
    """The configured Providers from the providers file, with ${VAR} substituted. Raises ValueError for
    a bad file or entry (the Gateway must not start half-configured)."""
    s = settings or GatewaySettings()
    try:
        raw = json.loads(Path(s.providers_file).read_text())
    except (OSError, json.JSONDecodeError) as e:
        raise ValueError(f"providers file {s.providers_file}: {type(e).__name__}: {e}") from e
    env = env_values(s)
    out: list[ProviderConfig] = []
    for item in raw.get("providers", []):
        entry = ProviderEntry.model_validate(_substitute(item, env))
        if entry.base_url.strip():
            out.append(_entry_config(entry, s, env))
    names = [p.name for p in out]
    if len(names) != len(set(names)):
        raise ValueError(f"providers file {s.providers_file}: duplicate Provider names {sorted(names)}")
    return out


def build_registry(settings: GatewaySettings | None = None) -> ProviderRegistry:
    """Registry from the providers file (MEDX_GATEWAY_PROVIDERS_FILE) and the MEDX_GATEWAY_* allowlists.

    Rules Providers are not listed here: they are registered with their handler (Gateway.register_rule).
    """
    s = settings or GatewaySettings()
    return ProviderRegistry(load_providers(s), external_allowlist=s.external_allowlist,
                            local_only_allowlist=s.local_only_allowlist)
