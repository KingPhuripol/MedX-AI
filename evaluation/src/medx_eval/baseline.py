"""The Single-Prompt baseline: the same Provider reads the whole Snapshot in one prompt.

One Gateway call per stage (the Gateway's one repair call is allowed, as in the Case Graph, and counted).
No Readers, no Red-flag rules, no Executor, no hard Abstention rule: the model must do all of it itself.
- T1 call: summary, one department, Red-flag alerts (ids from the rule catalogue) or an abstain reply.
- T3 call: medication issues, as the contract's `PharmaResponse`.
Replies are checked like node replies (`to_outputs()` and `check_output()`: known cites, valid types).
The prompt text is its own; it is logged under the revision `single-prompt-1`.
"""

from __future__ import annotations

import json
import time
from typing import Annotated, Any, Protocol

from medx_contracts.graph import ProviderRef
from medx_contracts.model_io import (
    AbstainResponse,
    DepartmentResponse,
    PharmaResponse,
    RunContext,
    render_inputs,
    to_outputs,
)
from medx_contracts.nodes import NodeKind, ReasoningTask
from medx_contracts.outputs import Alert
from medx_contracts.workflow import ReferralDepartment
from medx_gateway import GatewayError
from medx_graph.nodes import red_flag, red_flag_symptoms
from pydantic import Field, TypeAdapter, ValidationError

from .cases import EvalCase, normalise_label
from .outcome import PatientOutcome

PROMPT_REVISION = "single-prompt-1"


class SinglePromptT1(DepartmentResponse):
    """DepartmentResponse plus the Red-flag alerts the model finds."""

    red_flags: list[Alert] = Field(
        default_factory=list, description="Red-flag alerts. `rule_id` must come from the catalogue in the prompt.")


T1_RESPONSE = Annotated[SinglePromptT1 | AbstainResponse, Field(discriminator="status")]


class ChatPort(Protocol):
    """What the baseline needs: `Gateway.structured()` (a fake with the same signature works in tests)."""

    async def structured(self, provider: ProviderRef, messages: list[dict[str, Any]], *, validate: Any,
                         schema: dict, schema_name: str, inputs: list, max_calls: int | None = None,
                         call_id_sink: list[str] | None = None, prompt_revision: str | None = None) -> Any: ...


_DEPARTMENT_CODES = ", ".join(d.value for d in ReferralDepartment)
"""The same department codes the Case Graph's T1 Reasoning Node may answer (medx_gateway.node_io)."""


def red_flag_catalogue() -> str:
    """The Red-flag rule ids with a plain description, one per line (read from the Red-flag Node's rule tables)."""
    lines = [f"- {r.rule_id}: {r.label} {r.op} {r.threshold:g}{r.unit} ({r.severity.value})" for r in red_flag.RULES]
    lines.append(f"- {red_flag.SHOCK_INDEX_RULE}: heart rate / systolic BP >= {red_flag.SHOCK_INDEX_THRESHOLD:g}")
    lines += [f"- {rule_id}: NEWS2 early warning score from the newest vitals"
              for rule_id in red_flag.NEWS2_RULES]
    lines += [f"- {r.rule_id}: patient reports: {r.label.lower()}" for r in red_flag_symptoms.RULES_05]
    return "\n".join(lines)


_RULES = """Rules:
- Use only the inputs in the user message. Each input starts with its id in square brackets, e.g. [it-intake].
- `cites` lists the ids your answer is based on. It must not be empty when status is "ok".
  Use only ids shown in the inputs. Never invent ids.
- Never state a value (vital sign, lab value, dose, duration) that is not in the inputs.
- Answer when the data is thin but enough. Reply with status "abstain" (a reason and the missing data) only
  when the inputs really cannot support an answer.
- Write text fields in English with standard medical terms. Inputs may be in Thai.
- You support staff; you do not decide. Never say the patient has been referred or treated. No confidence scores."""


def _system(role: str, schema: dict) -> str:
    return f"{role}\n\n{_RULES}\n\nReply with one JSON object that matches this JSON Schema, and nothing else:\n" \
           f"{json.dumps(schema, ensure_ascii=False)}"


def t1_messages(items: list, schema: dict) -> list[dict[str, Any]]:
    role = (
        "You are a triage assistant. You get one patient's whole record at once. In one reply: summarise the case "
        "for the nurse; suggest one department (`department` is one of " + _DEPARTMENT_CODES + "; other plausible "
        "ones go in `alternatives`); and list in `red_flags` every danger sign "
        "the record shows, using only these rule ids (an empty list means none):\n" + red_flag_catalogue())
    return [{"role": "system", "content": _system(role, schema)}, {"role": "user", "content": render_inputs(items)}]


def t3_messages(items: list, schema: dict) -> list[dict[str, Any]]:
    role = (
        "You are a pharmacist's assistant. You get one patient's whole record at once. Compare the new medication "
        "orders with the prior, reported and home medicines and with the allergies, and list the issues in `issues`. "
        "`issue_type` is one of duplicate_therapy, dose_mismatch, frequency_mismatch, omission, allergy_conflict, "
        "or not_checked for a check you could not make. Give each issue a short `rule_id` of your own, the drugs, "
        "the ids of the inputs it comes from in `conflicting_sources`, and an `explanation`. No issues: an empty list.")
    return [{"role": "system", "content": _system(role, schema)}, {"role": "user", "content": render_inputs(items)}]


def _schema(model: Any, input_ids: list[str], *, reasoning: bool) -> dict:
    """Same guided-decoding strictness as the node prompts: `status` and `cites` required, cites limited to the
    ids shown (Reasoning replies need at least one)."""
    schema = TypeAdapter(model).json_schema()
    if "oneOf" in schema:
        schema["anyOf"] = schema.pop("oneOf")
        schema.pop("discriminator", None)
    for obj in [schema, *schema.get("$defs", {}).values()]:
        props = obj.get("properties", {})
        required = obj.setdefault("required", [])
        if "status" in props and "status" not in required:
            required.insert(0, "status")
        if "cites" in props and props.get("status", {}).get("const", "ok") == "ok":
            if "cites" not in required:
                required.append("cites")
            props["cites"]["items"] = {"type": "string", "enum": sorted(set(input_ids))}
            if reasoning:
                props["cites"]["minItems"] = 1
    if not schema.get("required"):
        schema.pop("required", None)
    return schema


def _validator(model: Any, ctx: RunContext, items: list):
    adapter = TypeAdapter(model)

    def validate(raw: str) -> tuple[Any, str | None]:
        try:
            response = adapter.validate_json(raw)
        except ValidationError as e:
            return None, str(e)
        _, problems = to_outputs(response, ctx, items)
        return (None, "; ".join(problems)) if problems else (response, None)

    return validate


def baseline_ref(ref: ProviderRef) -> ProviderRef:
    """The Provider's ref without the Gateway's node prompt revision, so this prompt can log its own."""
    return ref.model_copy(update={"params": {k: v for k, v in ref.params.items() if k != "prompt_version"}})


class SinglePromptArm:
    mode = "single-prompt"

    def __init__(self, name: str, provider_name: str, ref: ProviderRef, chat: ChatPort, *, max_calls: int = 2) -> None:
        self.name, self.provider, self.ref, self.chat, self.max_calls = name, provider_name, baseline_ref(ref), chat, \
            max_calls
        self.revision = ref.model_version or ""

    async def run(self, case: EvalCase) -> PatientOutcome:
        started = time.perf_counter()
        out = PatientOutcome(case.patient_id)
        snapshot = case.snapshot()
        items = sorted(snapshot.items, key=lambda i: (i.available_at, i.item_id))
        if case.gold.t1_labelled or case.gold.red_flags is not None:
            response = await self._ask(out, "t1", case, items, T1_RESPONSE, NodeKind.REASONING, ReasoningTask.DEPARTMENT)
            if isinstance(response, AbstainResponse):
                out.abstained, out.red_flags = True, []
            elif response is not None:
                out.department = normalise_label(response.department)
                out.red_flags = sorted({normalise_label(a.rule_id) for a in response.red_flags
                                        if not a.rule_id.startswith("coverage.")})
            else:
                out.t1_failed = True
        if case.gold.medication_issues is not None:
            response = await self._ask(out, "t3", case, items, PharmaResponse, NodeKind.PHARMA_AGENT, None)
            if response is None:
                out.t3_failed = True
            else:
                out.issues = sorted(i.issue_type.value for i in response.issues)
        out.wall_s = time.perf_counter() - started
        return out

    async def _ask(self, out: PatientOutcome, stage: str, case: EvalCase, items: list, model: Any, kind: NodeKind,
                   task: ReasoningTask | None) -> Any:
        ids = [i.item_id for i in items]
        schema = _schema(model, ids, reasoning=stage == "t1")
        ctx = RunContext(graph_id=f"single-prompt-{stage}", node_id=f"single_prompt_{stage}", kind=kind, task=task,
                         produced_at=case.assessment_time, id_prefix=f"o-single-prompt-{stage}")
        messages = (t1_messages if stage == "t1" else t3_messages)(items, schema)
        sink: list[str] = []
        try:
            result = await self.chat.structured(
                self.ref, messages, validate=_validator(model, ctx, items), schema=schema,
                schema_name=f"single_prompt_{stage}_response", inputs=items, max_calls=self.max_calls,
                call_id_sink=sink, prompt_revision=PROMPT_REVISION)
        except GatewayError as e:
            out.model_calls += len(dict.fromkeys([*sink, *e.call_ids]))
            out.failures.append(f"{stage}: {e.code}")
            return None
        out.model_calls += len(dict.fromkeys([*sink, *result.call_ids]))
        return result.value
