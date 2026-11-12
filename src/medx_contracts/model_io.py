"""What the model sees and what it must reply with (Sem1 R24 target behaviours; also R70).

The stored outputs in outputs.py carry bookkeeping the model must not invent (ids,
graph, time, data policy). The model only fills a small *response* object; the
Executor wraps it into stored NodeOutputs with `to_outputs()`, which also runs
`check_output()`.

Target behaviours (DESIGN.md C2, C6; docs/R24-target-behaviours.md):
1. Reply with JSON that matches `response_model(node)`. Serve with guided decoding
   (vLLM `response_format={"type": "json_schema", ...}` using `response_schema(node)`),
   but the model is trained to produce valid JSON without it.
2. Cite only the ids shown in the prompt (`[it-...]`, `[o-...]`). Never invent ids.
3. Abstain instead of guessing. The Executor abstains by rule BEFORE calling the
   model (`rule_abstention()`); the model may also abstain when the data it got
   does not support an answer (e.g. a transcript that never states the complaint).
4. Never state a value (vital, lab, dose) that is not in the inputs.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from .common import Contract, DataPolicy, MedicationEntry, TypeName, most_restrictive
from .data import CTVolume, CXRImage, MRIVolume
from .nodes import NodeKind, ProviderKind, ReasoningTask, missing_for_task
from .outputs import (
    Abstention,
    CareSuggestion,
    CaseSummary,
    DepartmentSuggestion,
    Finding,
    Findings,
    MedicationIssue,
    MedicationIssues,
    OutputBase,
    check_output,
    read_types_of,
)

# ---------------------------------------------------------------- responses (what the model emits)


class _Response(Contract):
    cites: list[str] = Field(default_factory=list, description="Ids from the prompt that this answer is based on.")


class ReaderResponse(_Response):
    """Reader: Text, Reader: Vitals & Labs, and image Readers that answer in text."""

    status: Literal["ok"] = "ok"
    summary: str
    findings: list[Finding] = Field(default_factory=list)
    medications: list[MedicationEntry] = Field(default_factory=list)
    allergies: list[str] = Field(default_factory=list)


class DepartmentResponse(_Response):
    status: Literal["ok"] = "ok"
    summary: str
    key_points: list[str] = Field(default_factory=list)
    department: str
    rationale: str
    alternatives: list[str] = Field(default_factory=list)


class CareResponse(_Response):
    status: Literal["ok"] = "ok"
    summary: str
    key_points: list[str] = Field(default_factory=list)
    suggested_tests: list[str] = Field(default_factory=list)
    data_to_collect: list[str] = Field(default_factory=list)
    initial_care: list[str] = Field(default_factory=list)
    rationale: str
    missing_data: list[str] = Field(default_factory=list)


class PharmaResponse(_Response):
    """Own-model Pharma Agent: issues with explanations for the pharmacist."""

    status: Literal["ok"] = "ok"
    issues: list[MedicationIssue] = Field(default_factory=list)


class AbstainResponse(Contract):
    status: Literal["abstain"] = "abstain"
    reason: str
    missing_data: list[str] = Field(min_length=1)


def _either(ok: type[BaseModel]):
    return Annotated[ok | AbstainResponse, Field(discriminator="status")]


def response_model(kind: NodeKind, task: ReasoningTask | None = None):
    """The response type for a node (a type or an annotated union)."""
    if kind is NodeKind.REASONING:
        if task is ReasoningTask.DEPARTMENT:
            return _either(DepartmentResponse)
        if task is ReasoningTask.CARE:
            return _either(CareResponse)
        raise ValueError("reasoning needs a task")
    if kind is NodeKind.PHARMA_AGENT:
        return PharmaResponse
    if kind in (NodeKind.READER_TEXT, NodeKind.READER_VITALS_LABS, NodeKind.READER_CXR, NodeKind.READER_CT_MRI):
        return ReaderResponse
    raise ValueError(f"{kind} is not run by a language model")


def response_schema(kind: NodeKind, task: ReasoningTask | None = None) -> dict:
    """JSON Schema for guided decoding and for the prompt.

    Unions use plain anyOf (no `discriminator` keyword), which guided-decoding backends
    handle more reliably than oneOf. The `status` literal keeps the branches disjoint.
    """
    schema = TypeAdapter(response_model(kind, task)).json_schema()
    if "oneOf" in schema:
        schema["anyOf"] = schema.pop("oneOf")
        schema.pop("discriminator", None)
    return schema


def parse_response(raw: str, kind: NodeKind, task: ReasoningTask | None = None):
    """(response, None) or (None, error message). Use for metrics: schema-valid rate."""
    try:
        return TypeAdapter(response_model(kind, task)).validate_json(raw), None
    except ValidationError as e:
        return None, str(e)


# ---------------------------------------------------------------- inputs (what the model sees)

_ITEM_BOOKKEEPING = {"item_id", "patient_id", "encounter_id", "data_type", "source", "data_policy", "available_at"}
_OUTPUT_BOOKKEEPING = {"output_id", "output_type", "graph_id", "node_id", "produced_at", "data_policy", "cites"}
_IMAGE_TYPES = (CXRImage, CTVolume, MRIVolume)


def _id_of(x) -> str:
    return getattr(x, "item_id", None) or x.output_id


def render_inputs(inputs: list) -> str:
    """Plain-text block of a node's inputs, each headed by the id the model must cite.

    Images are listed but not inlined: the Gateway attaches them (image_items()) or
    passes ImageTokens to the own model. ConfirmedResult shows only accepted outputs.
    """
    blocks: list[str] = []
    for x in inputs:
        if isinstance(x, OutputBase):
            body = x.model_dump(mode="json", exclude=_OUTPUT_BOOKKEEPING)
            head = f"[{x.output_id}] {x.output_type}"
            if x.output_type == TypeName.IMAGE_TOKENS:
                blocks.append(f"{head} (image embeddings of {x.source_item_id}, passed to the model directly)")
                continue
        elif x.data_type == TypeName.CONFIRMED_RESULT:
            head = f"[{x.item_id}] staff decision by {x.actor_role.value}"
            body = {
                "accepted": [
                    {"type": o.output_type.value, **o.model_dump(mode="json", exclude=_OUTPUT_BOOKKEEPING)}
                    for o in x.accepted()
                ],
                "rejected": [r.output_type.value for r in x.reviews if r.final_output is None],
                "comment": x.comment,
            }
        else:
            head = f"[{x.item_id}] {x.data_type}"
            if isinstance(x, _IMAGE_TYPES):
                blocks.append(f"{head} (image attached)")
                continue
            body = x.model_dump(mode="json", exclude=_ITEM_BOOKKEEPING | {"utterances"})
        body = {k: v for k, v in body.items() if v not in (None, [], {})}
        blocks.append(f"{head}\n{json.dumps(body, ensure_ascii=False)}")
    return "\n\n".join(blocks)


def image_items(inputs: list) -> list:
    """Image items the Gateway must attach to a multimodal request (non-own Providers)."""
    return [x for x in inputs if isinstance(x, _IMAGE_TYPES)]


# ---------------------------------------------------------------- response -> stored outputs


class RunContext(Contract):
    """What the Executor knows when it stores a node's result."""

    graph_id: str
    node_id: str
    kind: NodeKind
    task: ReasoningTask | None = None
    produced_at: datetime
    id_prefix: str = Field(description="New output ids are f'{id_prefix}-{suffix}'.")


def inputs_policy(inputs: list) -> DataPolicy:
    return most_restrictive([x.data_policy for x in inputs if x.data_policy is not None])


def rule_abstention(ctx: RunContext, inputs: list) -> Abstention | None:
    """Run BEFORE calling the model. Returns the Abstention to store, or None to go ahead."""
    if ctx.kind is not NodeKind.REASONING:
        return None
    missing = missing_for_task(ctx.task, read_types_of(inputs))
    if not missing:
        return None
    return Abstention(
        output_id=f"{ctx.id_prefix}-abstain", graph_id=ctx.graph_id, node_id=ctx.node_id,
        produced_at=ctx.produced_at, data_policy=inputs_policy(inputs),
        reason="Required data is missing.", missing_data=missing,
    )


def to_outputs(response, ctx: RunContext, inputs: list) -> tuple[list[OutputBase], list[str]]:
    """Wrap a parsed response into stored outputs and check them. Store only if problems == [].

    A response that can't become a valid output (e.g. a suggestion with no cites) gives
    ([], [reason]) instead of raising, so the Executor can log it and mark the node failed.
    """
    try:
        outs = _build(response, ctx, inputs)
    except ValidationError as e:
        return [], [f"{ctx.node_id}: response does not make a valid output: {e.errors()[0]['msg']}"]
    return outs, [p for o in outs for p in check_output(o, inputs)]


def _build(response, ctx: RunContext, inputs: list) -> list[OutputBase]:
    base = {"graph_id": ctx.graph_id, "node_id": ctx.node_id, "produced_at": ctx.produced_at,
                "data_policy": inputs_policy(inputs)}
    pid = ctx.id_prefix
    outs: list[OutputBase]
    if isinstance(response, AbstainResponse):
        outs = [Abstention(output_id=f"{pid}-abstain", reason=response.reason,
                           missing_data=response.missing_data, **base)]
    elif isinstance(response, ReaderResponse):
        read = sorted({TypeName(x.data_type) for x in inputs if hasattr(x, "item_id")})
        outs = [Findings(output_id=f"{pid}-findings", cites=response.cites, read_types=read,
                         summary=response.summary, findings=response.findings,
                         medications=response.medications, allergies=response.allergies, **base)]
    elif isinstance(response, DepartmentResponse | CareResponse):
        summary = CaseSummary(output_id=f"{pid}-summary", cites=response.cites, summary=response.summary,
                              key_points=response.key_points, **base)
        if isinstance(response, DepartmentResponse):
            main = DepartmentSuggestion(output_id=f"{pid}-department", cites=response.cites,
                                        department=response.department, rationale=response.rationale,
                                        alternatives=response.alternatives, **base)
        else:
            main = CareSuggestion(output_id=f"{pid}-care", cites=response.cites,
                                  suggested_tests=response.suggested_tests, data_to_collect=response.data_to_collect,
                                  initial_care=response.initial_care, rationale=response.rationale,
                                  missing_data=response.missing_data, **base)
        outs = [summary, main]
    elif isinstance(response, PharmaResponse):
        outs = [MedicationIssues(output_id=f"{pid}-issues", cites=response.cites, issues=response.issues, **base)]
    else:
        raise TypeError(f"unknown response {type(response).__name__}")
    return outs


# ---------------------------------------------------------------- behaviour checks for evaluation (R21)

_NUMBER = re.compile(r"(?<![\w.])\d+(?:\.\d+)?")


def unsupported_numbers(response, inputs: list) -> list[str]:
    """Numbers in the reply that appear nowhere in the inputs (behaviour 4: no invented values).

    A cheap screen, not proof: "2 days" vs "48 hours" will be flagged, and a copied number
    used wrongly will not. Report it as a rate over a test set.
    """
    if isinstance(response, AbstainResponse):
        return []
    seen = {float(n) for n in _NUMBER.findall(render_inputs(inputs))}
    text = json.dumps(response.model_dump(mode="json", exclude={"cites"}), ensure_ascii=False)
    return sorted({n for n in _NUMBER.findall(text) if float(n) not in seen})


# ---------------------------------------------------------------- Gateway guard (R72, run time)


def gateway_refusal(provider_kind: ProviderKind, inputs: list) -> str | None:
    """The Gateway calls this before every model request. None = allowed.

    External Providers never get local_only data (MIMIC, hospital, or anything derived
    from them). check_graph() already blocks such graphs; this catches anything else.
    """
    if provider_kind is ProviderKind.EXTERNAL_MODEL and inputs_policy(inputs) is DataPolicy.LOCAL_ONLY:
        local = [_id_of(x) for x in inputs if x.data_policy is DataPolicy.LOCAL_ONLY]
        return f"refused: local_only data {local} cannot go to an external provider"
    return None
