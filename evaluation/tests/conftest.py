"""Shared test helpers: the synthetic fixture, a scripted ModelPort (Case Graph) and a scripted chat (Single-Prompt).
No network. The scripted model follows the pattern of graph/tests/conftest.py (`FakeModel`)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from medx_contracts.graph import ProviderRef
from medx_contracts.model_io import AbstainResponse, DepartmentResponse, ReaderResponse, RunContext, to_outputs
from medx_contracts.nodes import NodeKind, ProviderKind
from medx_contracts.outputs import Finding
from medx_gateway import InvalidOutputError
from medx_graph import FailureKind, ModelResult, NodeFailure, ProviderProfile, demo_profile

from medx_eval.cases import EvalCase, load_cases

FIXTURE = Path(__file__).parent / "fixtures" / "cases.jsonl"


def provider_ref(name: str, version: str = "1") -> ProviderRef:
    return ProviderRef(kind=ProviderKind.OWN_MODEL, name=name, model_version=version,
                       params={"prompt_version": "gw-2"})


def profile_for(name: str) -> ProviderProfile:
    """demo_profile() with Reader: Text and Reasoning: department given to the Provider `name`."""
    defaults = dict(demo_profile().defaults)
    for key in ("reader_text", "reasoning.department", "reasoning.care"):
        defaults[key] = provider_ref(name)
    return ProviderProfile(name=f"test-{name}", defaults=defaults)


def truth(cases: list[EvalCase]) -> dict[str, str]:
    """patient -> the main gold department (patients that should abstain are left out)."""
    return {c.patient_id: c.gold.departments[0] for c in cases if c.gold.departments}


def patient_of(ctx: RunContext) -> str:
    """The graph arm names its graphs `eval-<patient>-<stage>`."""
    return ctx.graph_id.removeprefix("eval-").rsplit("-", 1)[0]


class ScriptedModel:
    """A ModelPort that answers like a model that is right except where told otherwise.

    - Reader: Text copies the intake's `extracted` fields (symptoms, allergies, medications).
    - Reasoning: department is `answers[provider.name][patient]`, falling back to `answers["*"]`.
    - `abstain`: patients whose Reasoning replies "abstain". `fail`: patients whose Reasoning call fails.
    - `delay` slows each call so concurrency tests can overlap patients.
    """

    def __init__(self, answers: dict[str, dict[str, str]], *, abstain: set[str] = frozenset(),
                 fail: set[str] = frozenset(), delay: float = 0.0) -> None:
        self.answers, self.abstain, self.fail, self.delay = answers, set(abstain), set(fail), delay
        self.calls: list[tuple[str, str, str]] = []
        """(provider name, node id, patient) per call."""

    async def run_node(self, provider: ProviderRef, ctx: RunContext, inputs: list, *, max_calls: int = 2,
                       call_id_sink: list[str] | None = None) -> ModelResult:
        patient = patient_of(ctx)
        self.calls.append((provider.name, ctx.node_id, patient))
        call_id = f"call-{len(self.calls)}"
        if call_id_sink is not None:
            call_id_sink.append(call_id)
        if self.delay:
            await asyncio.sleep(self.delay)
        ids = [getattr(x, "item_id", None) or x.output_id for x in inputs]
        if ctx.kind is NodeKind.READER_TEXT:
            text = inputs[0]
            fields = getattr(text, "extracted", None)
            reply = ReaderResponse(
                cites=ids[:1], summary="Synthetic reading.",
                findings=[Finding(label=s, evidence=ids[:1]) for s in (fields.symptoms if fields else [])],
                medications=list(fields.medications) if fields else [], allergies=list(fields.allergies) if fields else [])
        elif patient in self.fail:
            return ModelResult(problem=NodeFailure(FailureKind.INVALID_OUTPUT, "scripted failure"), call_ids=[call_id])
        elif patient in self.abstain:
            reply = AbstainResponse(reason="the record is unclear", missing_data=["clear complaint"])
        else:
            department = self.answers.get(provider.name, self.answers.get("*", {})).get(patient, "internal_medicine")
            reply = DepartmentResponse(cites=ids, summary="Synthetic summary.", department=department,
                                       rationale="Synthetic rationale.")
        outputs, problems = to_outputs(reply, ctx, inputs)
        assert not problems, problems
        return ModelResult(outputs=outputs, abstained=isinstance(reply, AbstainResponse), call_ids=[call_id])


class ScriptedChat:
    """A chat port with the signature of `Gateway.structured()`: it builds a JSON reply, runs the baseline's own
    validator on it and returns the parsed response, as the Gateway does.

    `replies[provider name][patient]` is a dict with optional keys `department`, `red_flags` (rule ids), `issues`
    (issue types), `abstain` (True) and `fail` (True: the reply is invalid, so the call raises InvalidOutputError).
    """

    def __init__(self, replies: dict[str, dict[str, dict[str, Any]]]) -> None:
        self.replies = replies
        self.requests: list[dict[str, Any]] = []

    async def structured(self, provider: ProviderRef, messages: list[dict[str, Any]], *, validate: Any,
                         schema: dict, schema_name: str, inputs: list, max_calls: int | None = None,
                         call_id_sink: list[str] | None = None, prompt_revision: str | None = None) -> Any:
        patient = inputs[0].patient_id
        reply = self.replies.get(provider.name, {}).get(patient, {})
        stage = "t1" if "t1" in schema_name else "t3"
        call_id = f"chat-{len(self.requests) + 1}"
        self.requests.append({"provider": provider, "messages": messages, "schema": schema, "stage": stage,
                              "inputs": inputs, "max_calls": max_calls, "prompt_revision": prompt_revision,
                              "patient": patient})
        if call_id_sink is not None:
            call_id_sink.append(call_id)
        cites = [inputs[0].item_id]
        if reply.get("fail"):
            raw = "not json"
        elif stage == "t1" and reply.get("abstain"):
            raw = json.dumps({"status": "abstain", "reason": "unclear", "missing_data": ["intake"]})
        elif stage == "t1":
            raw = json.dumps({"status": "ok", "cites": cites, "summary": "s", "rationale": "r",
                              "department": reply.get("department", "internal_medicine"),
                              "red_flags": [{"rule_id": r, "severity": "warning", "message": "m"}
                                            for r in reply.get("red_flags", [])]})
        else:
            raw = json.dumps({"status": "ok", "cites": cites, "issues": [
                {"issue_type": t, "rule_id": f"baseline.{t}", "drugs": [{"name": "x"}], "explanation": "e"}
                for t in reply.get("issues", [])]})
        parsed, problem = validate(raw)
        if problem:
            raise InvalidOutputError("invalid reply", [call_id], code="invalid_output")
        return SimpleNamespace(value=parsed, call_ids=[call_id])


@pytest.fixture(scope="session")
def cases() -> list[EvalCase]:
    return load_cases(FIXTURE)
