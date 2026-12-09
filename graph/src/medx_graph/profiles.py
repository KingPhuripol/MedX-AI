"""Provider profiles: which Provider each node gets, as data (proposal 3.2.2 step 3)."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, Protocol

from medx_contracts.graph import ProviderRef
from medx_contracts.nodes import IMAGE_INPUT_PARAM, NodeKind, ProviderKind, ReasoningTask

from .compiler import CompileError, ProviderProfile, slot, slot_kind
from .nodes import pharma, red_flag, vitals

PROMPT_VERSION = "gw-2"
"""The Gateway's prompt revision (medx_gateway.node_io.PROMPT_VERSION) at the time of writing. A real
profile takes it from the Gateway with `profile_from_providers()`, so it can never drift."""

OWN_DEV = ProviderRef(kind=ProviderKind.OWN_MODEL, name="base-model-dev", model_version="0",
                      params={"prompt_version": PROMPT_VERSION})
"""The base model on the team's vLLM, same name and version as medx_contracts.examples.OWN."""

SPECIALIST_CXR = ProviderRef(kind=ProviderKind.SPECIALIST_MODEL, name="specialist:cxr", model_version="0")
"""The team-hosted CXR specialist (the Gateway's default specialist name). A real profile pins the
served revision with `profile_from_providers()`."""


MEDGEMMA_E4B = ProviderRef(kind=ProviderKind.OWN_MODEL, name="medgemma-2-e4b", model_version="0",
                           params={"prompt_version": PROMPT_VERSION, IMAGE_INPUT_PARAM: True})
"""MedGemma 2 E4B served by the team's vLLM (Gateway name `medgemma-2-e4b`). `image_input` is what the
Gateway sets for an own model that takes images; it makes Reader: CXR produce Findings. A real profile pins
the served revision with `profile_from_providers()`."""


def rules_profile_defaults() -> dict[str, ProviderRef]:
    """The slots run by this package's own rules handlers (vitals and labs, Red-flag, Pharma Agent)."""
    rules = ProviderKind.RULES
    return {
        slot(NodeKind.READER_VITALS_LABS): ProviderRef(
            kind=rules, name=vitals.PROVIDER_NAME, model_version=vitals.RULES_VERSION),
        slot(NodeKind.RED_FLAG): ProviderRef(
            kind=rules, name=red_flag.PROVIDER_NAME, model_version=red_flag.RULE_SET_VERSION),
        slot(NodeKind.PHARMA_AGENT): ProviderRef(
            kind=rules, name=pharma.PROVIDER_NAME, model_version=pharma.RULES_VERSION),
    }


def demo_profile() -> ProviderProfile:
    """Own model for text and Reasoning, rules for vitals, labs, Red-flag and the Pharma Agent, and the
    CXR specialist for Reader: CXR (text Findings, which any Reasoning Provider can read).

    The own model's Encoder (ImageTokens, own-model Reasoning only) is an approved alternative for
    Reader: CXR, for Regenerate experiments; it is not served yet. The deferred CT/MRI specialist has a
    Findings interface compatible with either Reasoning Provider. Its local handler always reports unsupported without reading the volume.
    """
    return ProviderProfile(
        name="demo",
        defaults={
            **rules_profile_defaults(),
            slot(NodeKind.READER_TEXT): OWN_DEV,
            slot(NodeKind.READER_CXR): SPECIALIST_CXR,
            slot(NodeKind.READER_CT_MRI): ProviderRef(
                kind=ProviderKind.SPECIALIST_MODEL, name="unsupported:ct-mri", model_version="0"),
            slot(NodeKind.REASONING, ReasoningTask.DEPARTMENT): OWN_DEV,
            slot(NodeKind.REASONING, ReasoningTask.CARE): OWN_DEV,
        },
        approved={slot(NodeKind.READER_CXR): [OWN_DEV]},
    )


def medgemma_profile() -> ProviderProfile:
    """`demo_profile()` with MedGemma 2 E4B (self-hosted, takes images) for Reader: Text, Reader: CXR and
    both Reasoning Nodes. The CXR Reader sends the image to the model and gets Findings; no specialist is
    needed. The demo profile stays the default."""
    base = demo_profile()
    defaults = {
        **base.defaults,
        **{k: MEDGEMMA_E4B for k in (slot(NodeKind.READER_TEXT), slot(NodeKind.READER_CXR),
                                     slot(NodeKind.REASONING, ReasoningTask.DEPARTMENT),
                                     slot(NodeKind.REASONING, ReasoningTask.CARE))},
    }
    return ProviderProfile(name="medgemma", defaults=defaults, approved={slot(NodeKind.READER_CXR): [SPECIALIST_CXR]})


class ProviderInfoLike(Protocol):
    """What `profile_from_providers` needs from medx_gateway.registry.ProviderInfo (duck-typed, so
    this package does not import the Gateway)."""

    name: str

    def supports(self, kind: NodeKind, task: ReasoningTask | None = None) -> bool: ...

    def ref(self, params: dict[str, Any] | None = None) -> ProviderRef: ...


def profile_from_providers(
    name: str,
    providers: Iterable[ProviderInfoLike],
    defaults: dict[str, str],
    *,
    approved: dict[str, list[str]] | None = None,
    base: dict[str, ProviderRef] | None = None,
) -> ProviderProfile:
    """A ProviderProfile from the Gateway's `list_providers()`.

    `defaults` and `approved` map a slot (e.g. 'reader_text', 'reasoning.department') to Gateway
    Provider names. Each becomes `info.ref()`: pinned to the served revision and to the effective
    params (registry defaults plus prompt_version), so both land in the CacheKey. `base` fills the
    other slots (default: this package's rules handlers). Raises CompileError for an unknown
    Provider or one that does not serve the slot.
    """
    by_name = {p.name: p for p in providers}
    problems: list[str] = []

    def ref_for(key: str, provider_name: str) -> ProviderRef | None:
        info = by_name.get(provider_name)
        if info is None:
            problems.append(f"{key}: the Gateway has no Provider {provider_name!r}")
            return None
        kind, task = slot_kind(key)
        if not info.supports(kind, task):
            problems.append(f"{key}: Provider {provider_name!r} does not serve this slot")
            return None
        return info.ref()

    cxr = slot(NodeKind.READER_CXR)
    if cxr not in defaults:
        specialists = sorted(p.name for p in by_name.values()
                             if p.supports(NodeKind.READER_CXR) and p.ref().kind is ProviderKind.SPECIALIST_MODEL)
        if specialists:
            defaults = {**defaults, cxr: specialists[0]}
        else:
            # No specialist is configured: the run's own text Provider reads the image if it takes images
            # (an own_model with image_2d, e.g. MedGemma on staging). Never an external_model: a local_only
            # image would then fail check_graph for the whole compile. Otherwise the slot keeps `base`.
            text = by_name.get(defaults.get(slot(NodeKind.READER_TEXT), ""))
            if text is not None and text.supports(NodeKind.READER_CXR) \
                    and text.ref().kind is not ProviderKind.EXTERNAL_MODEL:
                defaults = {**defaults, cxr: text.name}
    out = dict(rules_profile_defaults() if base is None else base)
    for key, provider_name in defaults.items():
        ref = ref_for(key, provider_name)
        if ref is not None:
            out[key] = ref
    alts: dict[str, list[ProviderRef]] = {}
    for key, names in (approved or {}).items():
        alts[key] = [r for r in (ref_for(key, n) for n in names) if r is not None]
    if problems:
        raise CompileError(problems)
    return ProviderProfile(name=name, defaults=out, approved=alts)
