"""Model-backed handlers: Reader: Text and the Reasoning Node, through the ModelPort (S1-R74).

The Executor has already applied `rule_abstention()` before this runs (the hard rule gate,
DESIGN.md C2). A model may still abstain softly when the data it got does not support an answer
(R24 behaviour 3); that Abstention is stored as the node's output. This handler passes the call
through with the attempt's call budget and turns a reported problem into a NodeFailure.
"""

from __future__ import annotations

from dataclasses import replace

from medx_contracts.graph import GraphNode
from medx_contracts.model_io import RunContext

from ..ports import CallBudget, ModelPort, NodeFailure, NodeResult


class ModelHandler:
    def __init__(self, model: ModelPort) -> None:
        self.model = model

    async def __call__(self, node: GraphNode, ctx: RunContext, inputs: list,
                       budget: CallBudget | None = None) -> NodeResult | NodeFailure:
        budget = budget or CallBudget()
        res = await self.model.run_node(node.provider, ctx, inputs, max_calls=budget.max_calls,
                                        call_id_sink=budget.call_ids)
        call_ids = list(dict.fromkeys([*budget.call_ids, *res.call_ids]))
        if res.problem is not None:
            return replace(res.problem, call_ids=list(dict.fromkeys([*call_ids, *res.problem.call_ids])))
        return NodeResult(outputs=res.outputs, call_ids=call_ids)
