"""Connecting the runner to the Model Gateway: a ModelPort over `medx_gateway.run_node`, the Gateway built from a
Providers file, and a Provider profile per Provider name (the Provider swap changes only this).

`GatewayModelPort` mirrors the backend's (`medx_backend.runtime.gateway.GatewayModelPort`) without the database
link, so this package does not depend on the backend.
"""

from __future__ import annotations

from pathlib import Path

from medx_contracts.graph import ProviderRef
from medx_contracts.model_io import AbstainResponse, RunContext
from medx_contracts.nodes import NodeKind, ProviderKind, ReasoningTask
from medx_gateway import (
    CallLink,
    Gateway,
    GatewayError,
    GatewaySettings,
    JsonlCallSink,
    ProviderInfo,
    build_registry,
    run_node,
)
from medx_graph import (
    FailureKind,
    ModelResult,
    NodeFailure,
    ProviderProfile,
    model_failure,
    profile_from_providers,
)
from medx_graph.compiler import slot

UNSUPPORTED_CODES = frozenset({"unknown_provider", "no_rule_handler", "no_file_resolver"})
MODEL_SLOTS = [
    slot(NodeKind.READER_TEXT),
    slot(NodeKind.REASONING, ReasoningTask.DEPARTMENT),
]
"""The slots a model Provider fills. T1 and T3 need only these; T2 (Reasoning: care) is not evaluated."""


class GatewayModelPort:
    """medx_graph's ModelPort over the Model Gateway."""

    def __init__(self, gateway: Gateway) -> None:
        self.gateway = gateway

    async def run_node(self, provider: ProviderRef, ctx: RunContext, inputs: list, *, max_calls: int = 2,
                       call_id_sink: list[str] | None = None) -> ModelResult:
        link = CallLink(node_run_id=f"{ctx.graph_id}:{ctx.node_id}")
        try:
            res = await run_node(self.gateway, provider, ctx, inputs, call_id_sink=call_id_sink, link=link,
                                 max_calls=max_calls)
        except GatewayError as e:
            problem = model_failure(e)
            if e.code in UNSUPPORTED_CODES:
                problem.kind = FailureKind.UNSUPPORTED
            return ModelResult(problem=problem, call_ids=list(e.call_ids))
        if res.problems:
            failure = NodeFailure(FailureKind.INVALID_OUTPUT, "; ".join(res.problems), call_ids=list(res.call_ids),
                                  attempts=max(len(res.call_ids), 1))
            return ModelResult(call_ids=list(res.call_ids), problem=failure)
        return ModelResult(outputs=list(res.outputs), abstained=isinstance(res.response, AbstainResponse),
                           call_ids=list(res.call_ids))


def build_gateway(providers_file: Path | str, out_dir: Path | str) -> Gateway:
    """A Gateway for the Providers in `providers_file` (the Gateway's own file format, `${VAR}` allowed).

    Allowlists, keys and limits come from the usual MEDX_GATEWAY_* settings and `.env`, so the data-policy
    guard applies exactly as in the backend. Every call is logged to `<out_dir>/gateway-calls.jsonl`.
    """
    settings = GatewaySettings(providers_file=Path(providers_file), call_log_path=Path(out_dir) / "gateway-calls.jsonl")
    return Gateway(build_registry(settings), JsonlCallSink(settings.call_log_path),
                   max_image_bytes=settings.max_image_bytes, require_pinned=settings.require_pinned_revision)


def eval_profile(name: str, providers: list[ProviderInfo], provider_name: str) -> ProviderProfile:
    """A profile that gives `provider_name` Reader: Text and Reasoning: department. Rules slots
    keep the graph's own rules Providers. Raises CompileError if that Provider does not serve a slot."""
    return profile_from_providers(name, [p for p in providers if p.kind is not ProviderKind.RULES],
                                  {key: provider_name for key in MODEL_SLOTS})


def default_provider_names(providers: list[ProviderInfo]) -> list[str]:
    """Own-model Providers that serve all of T1's model slots, in file order (the default to evaluate)."""
    kind, task = NodeKind.REASONING, ReasoningTask.DEPARTMENT
    return [p.name for p in providers if p.kind is ProviderKind.OWN_MODEL
            and p.supports(NodeKind.READER_TEXT) and p.supports(kind, task)]

