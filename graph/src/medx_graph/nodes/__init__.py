"""Node handlers and the registry that picks one per node (S1-R74).

A handler is `async (node, ctx, inputs, budget) -> NodeResult | NodeFailure`; `budget` is the
attempt's CallBudget, which model handlers pass to the ModelPort and rules handlers ignore. The registry maps
(NodeKind, ProviderKind, task) to a handler; the task is None except for Reasoning, and a
registration with task None covers every task. A node with no handler fails as `unsupported`.

- `t1_registry(model)`: what T1 needs. Reader: Text and Reasoning through the ModelPort, Reader:
  Vitals & Labs and Red-flag as rules.
- `t2_registry(model)`: T1 plus the image Readers. Reader: CXR through the ModelPort with a
  specialist or external Provider (`image.py`); the own-model Encoder path and CT/MRI are
  registered as `unsupported` with the reason.
- `default_registry(model)`: T2 plus the Pharma Agent as rules (`pharma.py`). Every stage graph the
  Compiler makes (T1, T2, T3) runs on it; this is what the backend uses.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from functools import partial

from medx_contracts.graph import GraphNode
from medx_contracts.model_io import RunContext
from medx_contracts.nodes import NodeKind, ProviderKind, ReasoningTask

from ..ports import CallBudget, FailureKind, ModelPort, NodeFailure, NodeResult
from .ddinter import DDInterIndex
from .fest import FestIndex
from .image import CXRReaderHandler, OwnCXRReaderHandler, ct_mri_unsupported
from .model import ModelHandler
from .pharma import run_pharma
from .red_flag import run_red_flag
from .tmt import Catalogue
from .vitals import run_vitals_labs

Handler = Callable[[GraphNode, RunContext, list, CallBudget], Awaitable[NodeResult | NodeFailure]]
Key = tuple[NodeKind, ProviderKind, ReasoningTask | None]


class HandlerRegistry:
    """A NodeRunner that dispatches to registered handlers."""

    def __init__(self) -> None:
        self.handlers: dict[Key, Handler] = {}

    def register(self, kind: NodeKind, provider: ProviderKind, handler: Handler,
                 task: ReasoningTask | None = None) -> None:
        self.handlers[(kind, provider, task)] = handler

    def find(self, node: GraphNode) -> Handler | None:
        key = (node.kind, node.provider.kind)
        return self.handlers.get((*key, node.task)) or self.handlers.get((*key, None))

    async def run(self, node: GraphNode, ctx: RunContext, inputs: list,
                  budget: CallBudget | None = None) -> NodeResult | NodeFailure:
        handler = self.find(node)
        if handler is None:
            return NodeFailure(FailureKind.UNSUPPORTED, f"no handler for {node.kind} with a {node.provider.kind} Provider")
        return await handler(node, ctx, inputs, budget or CallBudget())


def t1_registry(model: ModelPort) -> HandlerRegistry:
    reg = HandlerRegistry()
    via_model = ModelHandler(model)
    for provider in (ProviderKind.OWN_MODEL, ProviderKind.EXTERNAL_MODEL):
        reg.register(NodeKind.READER_TEXT, provider, via_model)
        reg.register(NodeKind.REASONING, provider, via_model)
    reg.register(NodeKind.READER_VITALS_LABS, ProviderKind.RULES, run_vitals_labs)
    reg.register(NodeKind.RED_FLAG, ProviderKind.RULES, run_red_flag)
    return reg


def t2_registry(model: ModelPort) -> HandlerRegistry:
    reg = t1_registry(model)
    cxr = CXRReaderHandler(model)
    reg.register(NodeKind.READER_CXR, ProviderKind.SPECIALIST_MODEL, cxr)
    reg.register(NodeKind.READER_CXR, ProviderKind.EXTERNAL_MODEL, cxr)
    reg.register(NodeKind.READER_CXR, ProviderKind.OWN_MODEL, OwnCXRReaderHandler(model))
    for provider in (ProviderKind.OWN_MODEL, ProviderKind.EXTERNAL_MODEL, ProviderKind.SPECIALIST_MODEL):
        reg.register(NodeKind.READER_CT_MRI, provider, ct_mri_unsupported)
    return reg


def default_registry(model: ModelPort, *, catalogue: Catalogue | None = None,
                     fest: FestIndex | None = None, ddinter: DDInterIndex | None = None) -> HandlerRegistry:
    reg = t2_registry(model)
    handler = partial(run_pharma, catalogue=catalogue, fest=fest, ddinter=ddinter)
    reg.register(NodeKind.PHARMA_AGENT, ProviderKind.RULES, handler)
    return reg
