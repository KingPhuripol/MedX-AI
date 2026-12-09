"""Node types and the Node Library (Table 3.1).

The Node Library is data, not code: the Compiler (Sem1 R65) reads it to choose nodes,
check Provider assignments and wire edges by type.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Any

from pydantic import Field

from .common import Contract, TypeName


class NodeKind(StrEnum):
    READER_TEXT = "reader_text"
    READER_VITALS_LABS = "reader_vitals_labs"
    READER_CXR = "reader_cxr"
    READER_CT_MRI = "reader_ct_mri"
    RED_FLAG = "red_flag"
    PHARMA_AGENT = "pharma_agent"
    REASONING = "reasoning"
    HUMAN_CHECKPOINT = "human_checkpoint"


class ProviderKind(StrEnum):
    OWN_MODEL = "own_model"
    """The project's fine-tuned model (served by vLLM). May receive local-only data."""
    EXTERNAL_MODEL = "external_model"
    """Enterprise API. Synthetic / permitted data only - never MIMIC."""
    SPECIALIST_MODEL = "specialist_model"
    """Classifier or Segmentation model, run locally."""
    RULES = "rules"
    HUMAN = "human"
    """Nurse, doctor or pharmacist at a Human Checkpoint."""


class ReasoningTask(StrEnum):
    DEPARTMENT = "department"
    """T1: summary + department suggestion for the nurse."""
    CARE = "care"
    """T2: summary + care suggestions for the doctor."""


class NodeSpec(Contract):
    kind: NodeKind
    description: str
    accepts: frozenset[TypeName] = Field(description="Types this node may take as input.")
    produces: frozenset[TypeName] = Field(description="Types this node may output (depends on Provider).")
    providers: frozenset[ProviderKind]
    mandatory: bool = False
    is_reader: bool = False


class Requirement(Contract):
    """One thing a Reasoning task needs. Satisfied if ANY of the listed data types reached the node."""

    label: str = Field(description="Shown to staff in Abstention.missing_data when unmet.")
    any_of: frozenset[TypeName]


TASK_REQUIREMENTS: dict[ReasoningTask, tuple[Requirement, ...]] = {
    ReasoningTask.DEPARTMENT: (
        Requirement(label="intake history (ClinicalText)", any_of=frozenset({TypeName.CLINICAL_TEXT})),
        Requirement(label="vital signs (Vitals)", any_of=frozenset({TypeName.VITALS})),
    ),
    ReasoningTask.CARE: (
        Requirement(label="intake history (ClinicalText)", any_of=frozenset({TypeName.CLINICAL_TEXT})),
        Requirement(label="vital signs (Vitals)", any_of=frozenset({TypeName.VITALS})),
        Requirement(
            label="at least one test result (lab, X-ray, CT or MRI)",
            any_of=frozenset({TypeName.LAB_SERIES, TypeName.CXR_IMAGE, TypeName.CT_VOLUME, TypeName.MRI_VOLUME}),
        ),
    ),
}
"""When a Reasoning node must abstain (proposal 3.2.2). ALL requirements must be met.

Readers and the Pharma Agent need no rule here: the Compiler only adds them when their
data exists (a Reader per data type present; the Pharma Agent when a new_order list exists).
"""


def missing_for_task(task: ReasoningTask, available: set[TypeName]) -> list[str]:
    """Labels of unmet requirements, given the data types that actually reached the node.

    `available` = outputs.read_types_of(the node's Findings / ImageTokens inputs).
    After an ablation, the removed Reader's type is no longer available, so the node may
    abstain; that is the intended ablation behaviour.
    Empty list -> run the model. Non-empty -> output Abstention(missing_data=this list).
    """
    return [r.label for r in TASK_REQUIREMENTS[task] if not (r.any_of & available)]


_READER_TEXT_OUT = frozenset({TypeName.FINDINGS})
_IMAGE_OUT = frozenset({TypeName.IMAGE_TOKENS, TypeName.FINDINGS})

NODE_LIBRARY: dict[NodeKind, NodeSpec] = {
    spec.kind: spec
    for spec in [
        NodeSpec(
            kind=NodeKind.READER_TEXT,
            description="Reads clinical text (Voice Agent transcript, chief complaint, notes).",
            accepts=frozenset({TypeName.CLINICAL_TEXT, TypeName.CONFIRMED_RESULT}),
            produces=_READER_TEXT_OUT,
            providers=frozenset({ProviderKind.OWN_MODEL, ProviderKind.EXTERNAL_MODEL}),
            is_reader=True,
        ),
        NodeSpec(
            kind=NodeKind.READER_VITALS_LABS,
            description="Reads vital signs and lab series.",
            accepts=frozenset({TypeName.VITALS, TypeName.LAB_SERIES}),
            produces=_READER_TEXT_OUT,
            providers=frozenset({ProviderKind.RULES, ProviderKind.OWN_MODEL}),
            is_reader=True,
        ),
        NodeSpec(
            kind=NodeKind.READER_CXR,
            description="Reads a chest X-ray.",
            accepts=frozenset({TypeName.CXR_IMAGE}),
            produces=_IMAGE_OUT,
            providers=frozenset(
                {ProviderKind.OWN_MODEL, ProviderKind.EXTERNAL_MODEL, ProviderKind.SPECIALIST_MODEL}
            ),
            is_reader=True,
        ),
        NodeSpec(
            kind=NodeKind.READER_CT_MRI,
            description="Reads a CT or MRI volume.",
            accepts=frozenset({TypeName.CT_VOLUME, TypeName.MRI_VOLUME}),
            produces=_IMAGE_OUT,
            providers=frozenset(
                {ProviderKind.OWN_MODEL, ProviderKind.EXTERNAL_MODEL, ProviderKind.SPECIALIST_MODEL}
            ),
            is_reader=True,
        ),
        NodeSpec(
            kind=NodeKind.RED_FLAG,
            description="Checks danger signs with predefined rules. Mandatory in every graph.",
            accepts=frozenset({TypeName.FINDINGS, TypeName.VITALS, TypeName.CLINICAL_TEXT}),
            produces=frozenset({TypeName.ALERTS}),
            providers=frozenset({ProviderKind.RULES}),
            mandatory=True,
        ),
        NodeSpec(
            kind=NodeKind.PHARMA_AGENT,
            description="Compares new orders with prior and reported medications. Added when new orders exist.",
            accepts=frozenset({
                TypeName.MEDICATION_LIST, TypeName.HOME_MEDICATION_REVIEW, TypeName.ALLERGY_HISTORY,
                TypeName.CLINICAL_TEXT, TypeName.FINDINGS,
            }),
            produces=frozenset({TypeName.MEDICATION_ISSUES}),
            providers=frozenset({ProviderKind.OWN_MODEL, ProviderKind.RULES}),
        ),
        NodeSpec(
            kind=NodeKind.REASONING,
            description="Summarises the patient and suggests a department (T1) or care (T2).",
            accepts=frozenset({TypeName.FINDINGS, TypeName.IMAGE_TOKENS, TypeName.ALERTS}),
            produces=frozenset(
                {
                    TypeName.CASE_SUMMARY,
                    TypeName.DEPARTMENT_SUGGESTION,
                    TypeName.CARE_SUGGESTION,
                    TypeName.ABSTENTION,
                }
            ),
            providers=frozenset({ProviderKind.OWN_MODEL, ProviderKind.EXTERNAL_MODEL}),
        ),
        NodeSpec(
            kind=NodeKind.HUMAN_CHECKPOINT,
            description="Staff confirm, edit or reject. Mandatory in every graph.",
            accepts=frozenset(
                {
                    TypeName.CASE_SUMMARY,
                    TypeName.DEPARTMENT_SUGGESTION,
                    TypeName.CARE_SUGGESTION,
                    TypeName.ABSTENTION,
                    TypeName.MEDICATION_ISSUES,
                    TypeName.ALERTS,
                }
            ),
            produces=frozenset({TypeName.CONFIRMED_RESULT}),
            providers=frozenset({ProviderKind.HUMAN}),
            mandatory=True,
        ),
    ]
}

MANDATORY_NODES: frozenset[NodeKind] = frozenset(k for k, s in NODE_LIBRARY.items() if s.mandatory)


IMAGE_INPUT_PARAM = "image_input"
"""`ProviderRef.params` key the Gateway sets (true) on an own_model Provider that takes 2D images."""


def takes_images(params: Mapping[str, Any] | None) -> bool:
    """True if a ProviderRef's params say the own model takes images (IMAGE_INPUT_PARAM is true)."""
    return bool(params) and params.get(IMAGE_INPUT_PARAM) is True


def produces(
    kind: NodeKind,
    provider: ProviderKind,
    task: ReasoningTask | None = None,
    *,
    params: Mapping[str, Any] | None = None,
) -> frozenset[TypeName]:
    """Output types for a node kind under a given Provider (and task, for Reasoning).

    Image Readers output ImageTokens only with the project's own Encoder; any other
    Provider returns text Findings (proposal 3.2.1). An own model that takes images
    (`takes_images(params)`) reads a CXR into Findings too, so Reader: CXR with it makes Findings.
    CT/MRI stays ImageTokens for the own model.
    """
    spec = NODE_LIBRARY[kind]
    if kind is NodeKind.REASONING and task is not None:
        return TASK_OUTPUTS[task]
    if TypeName.IMAGE_TOKENS in spec.produces:
        if provider is ProviderKind.OWN_MODEL and not (kind is NodeKind.READER_CXR and takes_images(params)):
            return frozenset({TypeName.IMAGE_TOKENS})
        return spec.produces - {TypeName.IMAGE_TOKENS}
    return spec.produces


TASK_OUTPUTS: dict[ReasoningTask, frozenset[TypeName]] = {
    ReasoningTask.DEPARTMENT: frozenset(
        {TypeName.CASE_SUMMARY, TypeName.DEPARTMENT_SUGGESTION, TypeName.ABSTENTION}
    ),
    ReasoningTask.CARE: frozenset({TypeName.CASE_SUMMARY, TypeName.CARE_SUGGESTION, TypeName.ABSTENTION}),
}
"""Reasoning outputs per task. Abstention is always possible, so it must always be routed to staff."""


def accepts(kind: NodeKind, provider: ProviderKind) -> frozenset[TypeName]:
    """Input types for a node kind under a given Provider.

    ImageTokens are embeddings for the project's own backbone, so only a Reasoning
    Node running the project's own model can take them.
    """
    spec = NODE_LIBRARY[kind]
    if TypeName.IMAGE_TOKENS in spec.accepts and provider is not ProviderKind.OWN_MODEL:
        return spec.accepts - {TypeName.IMAGE_TOKENS}
    return spec.accepts
