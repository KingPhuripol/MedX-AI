"""Run one node through the Gateway (the ModelPort entry the graph runtime calls), plus the T1 demo task.

`run_node()` keeps its PoC signature; it now goes through `Gateway.dispatch()`, so the same call works
for vllm, external, specialist and rules Providers. Prompt, schema and validation live in `node_io`
and are re-exported here.
"""

from __future__ import annotations

from datetime import timedelta

from medx_contracts.examples import T1_TIME, demo_t1_outputs
from medx_contracts.graph import ProviderRef
from medx_contracts.model_io import RunContext
from medx_contracts.nodes import NodeKind, ReasoningTask

from .calllog import CallLink
from .gateway import Gateway
from .node_io import (
    COMMON_RULES,
    PROMPT_VERSION,
    ROLES,
    NodeResult,
    answer_model,
    at_least,
    build_messages,
    decoding_schema,
    id_of,
    node_validator,
    schema_name,
)

__all__ = [
    "COMMON_RULES",
    "PROMPT_VERSION",
    "ROLES",
    "NodeResult",
    "answer_model",
    "at_least",
    "build_messages",
    "decoding_schema",
    "id_of",
    "node_validator",
    "run_node",
    "run_t1_department",
    "schema_name",
    "t1_department_context",
    "t1_department_inputs",
]


async def run_node(gateway: Gateway, provider: str | ProviderRef, ctx: RunContext, inputs: list, *,
                   call_id_sink: list[str] | None = None, link: CallLink | None = None,
                   max_calls: int | None = None) -> NodeResult:
    """Run one node: rule abstention, or the Provider's adapter. See Gateway.dispatch().

    Raises GatewayError subclasses (InvalidOutputError if the reply is still invalid after the repair);
    their `call_ids` are on the error. Pass `call_id_sink` to keep the call ids if the task is cancelled
    mid-call, and `link` to tie the attempts to a NodeRun. `max_calls` bounds the HTTP calls, the repair
    included (None = 2, 1 = no repair); after a failure pass the budget that is left.
    """
    return await gateway.dispatch(provider, ctx, inputs, link=link, call_id_sink=call_id_sink, max_calls=max_calls)


# ---------------------------------------------------------------- the demo task: T1 department suggestion


def t1_department_inputs() -> list:
    """What the T1 Reasoning node receives in the demo graph: both Readers' Findings and the Red-flag Alerts.

    All synthetic (medx_contracts.examples), built from it-intake and it-vitals.
    """
    out = demo_t1_outputs()
    return [out["read_text"], out["read_vitals"], out["red_flag"]]


def t1_department_context(id_prefix: str) -> RunContext:
    return RunContext(graph_id="g-demo-t1", node_id="reasoning", kind=NodeKind.REASONING,
                      task=ReasoningTask.DEPARTMENT, produced_at=T1_TIME + timedelta(minutes=1), id_prefix=id_prefix)


async def run_t1_department(gateway: Gateway, provider: str | ProviderRef) -> NodeResult:
    name = provider.name if isinstance(provider, ProviderRef) else provider
    return await run_node(gateway, provider, t1_department_context(f"o-t1-{name}"), t1_department_inputs())
