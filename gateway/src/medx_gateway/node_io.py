"""Fixed model I/O for one language-model node (R24, model_io.py): prompt, guided-decoding schema,
reply validation, and the node result every adapter returns.

Abstention has two layers (DESIGN.md C2, R24 B3, model_io.py behaviour 3):
- hard: `rule_abstention()` stops the call when a task's required data did not reach the node;
- soft: when the data arrived but does not support an answer, the model may reply "abstain".
`allow_abstain=False` is a strict option (no abstain branch in the schema or prompt, and an abstain
reply counts as invalid); it is off by default because the contract and R24 allow soft abstention.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from typing import Any

from medx_contracts.common import DataPolicy, most_restrictive
from medx_contracts.model_io import (
    AbstainResponse,
    CareResponse,
    DepartmentResponse,
    RunContext,
    render_inputs,
    response_model,
    response_schema,
    to_outputs,
)
from medx_contracts.nodes import NodeKind, ProviderKind, ReasoningTask
from medx_contracts.outputs import Abstention, OutputBase
from medx_contracts.workflow import ReferralDepartment
from pydantic import TypeAdapter, ValidationError

from .calllog import Usage
from .validation import Problem, schema_names

PROMPT_VERSION = "gw-2"
"""Prompt / template revision. Logged as the call's prompt_revision and in params (so it lands in the CacheKey).
gw-1 (18 Nov 2026): no abstain option when the inputs suffice; Reader: CXR role added.
gw-2 (18 Nov 2026): soft abstention allowed again (R24 B3), as in the contract."""

_ABSTAIN_RULE = ('- Answer when the data is thin but enough. Reply with status "abstain" (a reason and the missing data) '
                 "only\n  when the inputs really cannot support an answer.")
_ANSWER_RULE = ("- The inputs meet this task's requirements, so answer; do not abstain. Say what is uncertain "
                "in the text\n  fields instead.")

COMMON_RULES = """Rules:
- Use only the inputs in the user message. Each input starts with its id in square brackets, e.g. [o-t1-text].
- `cites` lists the ids your answer is based on. It must not be empty when status is "ok".
  Use only ids shown in the inputs. Never invent ids.
- Never state a value (vital sign, lab value, dose, duration) that is not in the inputs.
{abstain_rule}
- Write text fields in English with standard medical terms. Inputs may be in Thai.
- You support staff; you do not decide. Never say the patient has been referred or treated. No confidence scores."""

_DEPARTMENT_CODES = ", ".join(d.value for d in ReferralDepartment)

ROLES: dict[tuple[NodeKind, ReasoningTask | None], str] = {
    (NodeKind.REASONING, ReasoningTask.DEPARTMENT): (
        "You are the Reasoning Node at triage (T1). Summarise the case for the nurse and suggest one department. "
        f"`department` is one department code: {_DEPARTMENT_CODES}. "
        "Put other plausible departments in `alternatives`, using the same codes. Take every Red-flag alert into account; "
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
    (NodeKind.READER_CXR, None): (
        "You are the Reader for a chest X-ray. The image is attached after the inputs. Report what the image "
        "shows as findings (present, absent or uncertain) with the image's id as evidence. "
        "Do not suggest departments or care."
    ),
    (NodeKind.PHARMA_AGENT, None): (
        "You are the Pharma Agent. Compare the new orders with prior and reported medications and allergies, "
        "and list issues for the pharmacist with an explanation and evidence ids."
    ),
}


def schema_name(kind: NodeKind, task: ReasoningTask | None) -> str:
    return f"{kind.value}_{task.value}_response" if task else f"{kind.value}_response"


def answer_model(kind: NodeKind, task: ReasoningTask | None):
    """The response type without the abstain branch."""
    if kind is NodeKind.REASONING:
        return {ReasoningTask.DEPARTMENT: DepartmentResponse, ReasoningTask.CARE: CareResponse}[task]
    return response_model(kind, task)


def _base_schema(kind: NodeKind, task: ReasoningTask | None, allow_abstain: bool) -> dict:
    if allow_abstain:
        return copy.deepcopy(response_schema(kind, task))
    return TypeAdapter(answer_model(kind, task)).json_schema()


def decoding_schema(kind: NodeKind, task: ReasoningTask | None, input_ids: list[str], *,
                    allow_abstain: bool = True) -> dict:
    """The schema sent for guided decoding: response_schema() made stricter, never looser.

    Every reply it allows is also a valid contract response, and replies are still validated with
    the contract types. It adds what the exported schema leaves optional (seen on 2026-11-17 with
    both PoC models at temperature 0):
    - `status` is required, because parse_response needs the union tag present (Qwen omitted it);
    - `cites` is required and may only hold ids that were in the prompt (B2);
    - Reasoning replies must cite at least one id (CaseSummary needs cites; both models sent []);
    - the abstain branch is left out when `allow_abstain` is False (the strict option).
    It also orders properties `status` first and `cites` last, so the model commits to the answer
    and cites after it has written it. Key order does not change validity.
    """
    schema = _base_schema(kind, task, allow_abstain)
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
        if task is ReasoningTask.DEPARTMENT and "department" in props:
            # The contract keeps these as free strings; guided decoding only allows the referral codes.
            codes = [d.value for d in ReferralDepartment]
            props["department"] = {**props["department"], "enum": codes}
            props["alternatives"]["items"] = {"type": "string", "enum": codes}
        if props:
            order = sorted(props, key=lambda k: (k != "status", k == "cites"))
            obj["properties"] = {k: props[k] for k in order}
    if not schema.get("required"):
        schema.pop("required", None)  # the union root is not an object
    return schema


def build_messages(kind: NodeKind, task: ReasoningTask | None, inputs: list, *,
                   allow_abstain: bool = True) -> list[dict[str, Any]]:
    """System: role + rules + response schema. User: render_inputs(inputs). Same layout as the R24 SFT example."""
    role = ROLES.get((kind, task))
    if role is None:
        raise ValueError(f"no prompt for {kind} / {task}")
    schema = json.dumps(_base_schema(kind, task, allow_abstain), ensure_ascii=False)
    rules = COMMON_RULES.format(abstain_rule=_ABSTAIN_RULE if allow_abstain else _ANSWER_RULE)
    system = f"{role}\n\n{rules}\n\nReply with one JSON object that matches this JSON Schema, and nothing else:\n{schema}"
    return [{"role": "system", "content": system}, {"role": "user", "content": render_inputs(inputs)}]


@dataclass
class NodeResult:
    """What every adapter returns for one node (the ModelPort result)."""

    outputs: list[OutputBase]
    problems: list[str]
    """From check_output. Store the outputs only if this is empty."""
    response: Any = None
    """The parsed model / specialist response; None for rules and for a rule Abstention."""
    call_ids: list[str] = field(default_factory=list)
    """For NodeRun.gateway_call_ids."""
    latency_ms: float = 0.0
    usage: Usage = field(default_factory=Usage)
    abstained_by_rule: bool = False
    """True when rule_abstention() decided the node (no Provider was called)."""
    provider_name: str | None = None
    provider_kind: ProviderKind | None = None
    revision: str | None = None
    """The Provider revision that produced the outputs (for the CacheKey)."""
    prompt_revision: str | None = None
    data_policy: DataPolicy | None = None
    """The strictest policy of the consumed inputs; every output is at least this strict."""

    @property
    def abstained(self) -> bool:
        return any(isinstance(o, Abstention) for o in self.outputs)

    @property
    def problem(self) -> str | None:
        return "; ".join(self.problems) or None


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


ABSTAIN_NOT_ALLOWED = ("This node runs in strict mode, where abstaining is not allowed. "
                       "Answer from the inputs and say what is uncertain in the text fields.")


def node_validator(ctx: RunContext, inputs: list, *, allow_abstain: bool = True):
    """Reply -> (response, None) or (None, Problem).

    Valid means: parses as response_model (B1), is not an abstention in strict mode (allow_abstain=False), AND becomes stored outputs that pass check_output (cites present and
    known, B2). Anything else gets one repair attempt with the problem shown to the model.
    The Problem's log summary holds only error types / codes, never the rejected values.
    """
    adapter = TypeAdapter(response_model(ctx.kind, ctx.task))
    known = schema_names(response_schema(ctx.kind, ctx.task))

    def validate(raw: str) -> tuple[Any, Problem | None]:
        try:
            response = adapter.validate_json(raw)
        except ValidationError as e:
            return None, Problem.from_validation_error(e, known)
        if isinstance(response, AbstainResponse) and not allow_abstain:
            return None, Problem(detail=ABSTAIN_NOT_ALLOWED, summary="check_output: abstain_not_allowed",
                                 code="abstain_not_allowed")
        _, problems = to_outputs(response, ctx, inputs)
        if problems:
            codes = sorted({_problem_code(p) for p in problems})
            return None, Problem(detail="; ".join(problems), summary="check_output: " + ", ".join(codes),
                                 code="check_output")
        return response, None

    return validate


def at_least(outputs: list[OutputBase], policy: DataPolicy) -> list[OutputBase]:
    """Never store an output less restrictive than the policy of what the node consumed."""
    return [o if most_restrictive([policy, o.data_policy]) is o.data_policy
            else o.model_copy(update={"data_policy": most_restrictive([policy, o.data_policy])}) for o in outputs]


def id_of(x) -> str:
    return getattr(x, "item_id", None) or x.output_id
