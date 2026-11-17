"""Run one language-model node through the Gateway with the fixed model I/O (R24, model_io.py).

rule_abstention -> prompt (render_inputs + response schema) -> guided JSON -> parse_response
-> to_outputs + check_output. This is the per-node step the Executor (medx_graph, Nui) will own;
it lives here so the PoC can run end to end.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from medx_contracts.common import DataPolicy, most_restrictive
from medx_contracts.examples import T1_TIME, demo_t1_outputs
from medx_contracts.graph import ProviderRef
from medx_contracts.model_io import (
    RunContext,
    render_inputs,
    response_model,
    response_schema,
    rule_abstention,
    to_outputs,
)
from medx_contracts.nodes import NodeKind, ReasoningTask
from medx_contracts.outputs import OutputBase
from pydantic import TypeAdapter, ValidationError

from .calllog import Usage
from .gateway import Gateway, Problem, schema_names
from .policy import request_policy

PROMPT_VERSION = "poc-0"
"""Goes into the call's params, so it is logged and (via ProviderRef.params) lands in the CacheKey."""

COMMON_RULES = """Rules:
- Use only the inputs in the user message. Each input starts with its id in square brackets, e.g. [o-t1-text].
- `cites` lists the ids your answer is based on. It must not be empty when status is "ok".
  Use only ids shown in the inputs. Never invent ids.
- Never state a value (vital sign, lab value, dose, duration) that is not in the inputs.
- Answer when the data is thin but enough. Reply with status "abstain" (a reason and the missing data) only
  when the inputs really cannot support an answer.
- Write text fields in English with standard medical terms. Inputs may be in Thai.
- You support staff; you do not decide. Never say the patient has been referred or treated. No confidence scores."""

ROLES: dict[tuple[NodeKind, ReasoningTask | None], str] = {
    (NodeKind.REASONING, ReasoningTask.DEPARTMENT): (
        "You are the Reasoning Node at triage (T1). Summarise the case for the nurse and suggest one department. "
        "`department` is a short snake_case department code, e.g. emergency or internal_medicine. "
        "Put other plausible departments in `alternatives`. Take every Red-flag alert into account; "
        "you cannot clear an alert."
    ),
    (NodeKind.REASONING, ReasoningTask.CARE): (
        "You are the Reasoning Node for the doctor (T2). Summarise the case and suggest tests, data to collect "
        "and initial care, and list data that is still missing. Do not prescribe a drug and dose."
    ),
    (NodeKind.READER_TEXT, None): (
        "You are the Reader for clinical text. Report what the text says as findings (present, absent or "
        "uncertain) with evidence ids, plus medications and allergies mentioned. Do not suggest departments or care."
    ),
    (NodeKind.READER_VITALS_LABS, None): (
        "You are the Reader for vital signs and labs. Report abnormal and relevant values as findings with "
        "evidence ids. Do not suggest departments or care."
    ),
    (NodeKind.PHARMA_AGENT, None): (
        "You are the Pharma Agent. Compare the new orders with prior and reported medications and allergies, "
        "and list issues for the pharmacist with an explanation and evidence ids."
    ),
}


def schema_name(kind: NodeKind, task: ReasoningTask | None) -> str:
    return f"{kind.value}_{task.value}_response" if task else f"{kind.value}_response"


def decoding_schema(kind: NodeKind, task: ReasoningTask | None, input_ids: list[str]) -> dict:
    """The schema sent for guided decoding: response_schema() made stricter, never looser.

    Every reply it allows is also a valid contract response, and replies are still validated with
    the contract types. It adds what the exported schema leaves optional (seen on 2026-11-17 with
    both PoC models at temperature 0):
    - `status` is required, because parse_response needs the union tag present (Qwen omitted it);
    - `cites` is required and may only hold ids that were in the prompt (B2);
    - Reasoning replies must cite at least one id (CaseSummary needs cites; both models sent []).
    It also orders properties `status` first and `cites` last, so the model picks answer vs abstain
    explicitly and cites after it has written the answer. Key order does not change validity.
    """
    schema = copy.deepcopy(response_schema(kind, task))
    objects = [schema, *schema.get("$defs", {}).values()]
    for obj in objects:
        props = obj.get("properties", {})
        required = obj.setdefault("required", [])
        if "status" in props and "status" not in required:
            required.insert(0, "status")
        ok_branch = props.get("status", {}).get("const", "ok") == "ok"
        if "cites" in props and ok_branch:
            if "cites" not in required:
                required.append("cites")
            if input_ids:
                props["cites"]["items"] = {"type": "string", "enum": sorted(set(input_ids))}
            if kind is NodeKind.REASONING:
                props["cites"]["minItems"] = 1
        if props:
            order = sorted(props, key=lambda k: (k != "status", k == "cites"))
            obj["properties"] = {k: props[k] for k in order}
    if not schema.get("required"):
        schema.pop("required", None)  # the union root is not an object
    return schema


def build_messages(kind: NodeKind, task: ReasoningTask | None, inputs: list) -> list[dict[str, Any]]:
    """System: role + rules + response schema. User: render_inputs(inputs). Same layout as the R24 SFT example."""
    role = ROLES.get((kind, task))
    if role is None:
        raise ValueError(f"no prompt for {kind} / {task}")
    schema = json.dumps(response_schema(kind, task), ensure_ascii=False)
    system = f"{role}\n\n{COMMON_RULES}\n\nReply with one JSON object that matches this JSON Schema, and nothing else:\n{schema}"
    return [{"role": "system", "content": system}, {"role": "user", "content": render_inputs(inputs)}]


@dataclass
class NodeResult:
    outputs: list[OutputBase]
    problems: list[str]
    """From check_output. Store the outputs only if this is empty."""
    response: Any = None
    """The parsed model response; None when the node abstained by rule."""
    call_ids: list[str] = field(default_factory=list)
    """For NodeRun.gateway_call_ids."""
    latency_ms: float = 0.0
    usage: Usage = field(default_factory=Usage)

    @property
    def abstained_by_rule(self) -> bool:
        return self.response is None


_PROBLEM_CODES = (
    ("cites ids that were not among its inputs", "unknown_cites"),
    ("must cite", "missing_cites"),
    ("must be local_only", "policy_too_weak"),
    ("claims read_types", "read_types_mismatch"),
    ("source_item_id must be", "image_source_mismatch"),
    ("does not make a valid output", "invalid_output_build"),
)


def _problem_code(problem: str) -> str:
    return next((code for needle, code in _PROBLEM_CODES if needle in problem), "check_failed")


def node_validator(ctx: RunContext, inputs: list):
    """Reply -> (response, None) or (None, Problem).

    Valid means: parses as response_model (B1) AND becomes stored outputs that pass check_output
    (cites present and known, B2). Anything else is retried once with the problem shown to the model.
    The Problem's log summary holds only error types / codes, never the rejected values.
    """
    adapter = TypeAdapter(response_model(ctx.kind, ctx.task))
    known = schema_names(response_schema(ctx.kind, ctx.task))

    def validate(raw: str) -> tuple[Any, Problem | None]:
        try:
            response = adapter.validate_json(raw)
        except ValidationError as e:
            return None, Problem.from_validation_error(e, known)
        _, problems = to_outputs(response, ctx, inputs)
        if problems:
            codes = sorted({_problem_code(p) for p in problems})
            return None, Problem(detail="; ".join(problems), summary="check_output: " + ", ".join(codes))
        return response, None

    return validate


def at_least(outputs: list[OutputBase], policy: DataPolicy) -> list[OutputBase]:
    """Never store an output less restrictive than the policy the Gateway's guard used for the call."""
    return [o if most_restrictive([policy, o.data_policy]) is o.data_policy
            else o.model_copy(update={"data_policy": most_restrictive([policy, o.data_policy])}) for o in outputs]


async def run_node(gateway: Gateway, provider: str | ProviderRef, ctx: RunContext, inputs: list, *,
                   call_id_sink: list[str] | None = None) -> NodeResult:
    """Raises InvalidOutputError if the reply is still invalid after one retry (its call_ids are on the error).

    Pass `call_id_sink` to keep the call ids if the task is cancelled mid-call.
    """
    abstention = rule_abstention(ctx, inputs)
    if abstention is not None:  # required data missing: the model is not called
        return NodeResult(outputs=at_least([abstention], request_policy(inputs)), problems=[])
    res = await gateway.structured(
        provider,
        build_messages(ctx.kind, ctx.task, inputs),
        validate=node_validator(ctx, inputs),
        schema=decoding_schema(ctx.kind, ctx.task, [_id_of(x) for x in inputs]),
        schema_name=schema_name(ctx.kind, ctx.task),
        inputs=inputs,
        params={"prompt_version": PROMPT_VERSION},
        call_id_sink=call_id_sink,
    )
    outputs, problems = to_outputs(res.value, ctx, inputs)
    return NodeResult(outputs=at_least(outputs, res.data_policy), problems=problems, response=res.value,
                      call_ids=res.call_ids, latency_ms=res.latency_ms, usage=res.usage)


def _id_of(x) -> str:
    return getattr(x, "item_id", None) or x.output_id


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
