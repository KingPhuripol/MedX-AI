"""Image Readers (T2): Reader: CXR through the ModelPort; CT and MRI stay unsupported.

Reader: CXR runs with a `specialist_model` Provider (e.g. `specialist:cxr`, the team-hosted
classifier behind the Gateway's specialist adapter), an `external_model` that takes images
(synthetic images only), or a self-hosted `own_model` that declares image input (e.g. `medgemma-2-e4b`;
its ProviderRef has `image_input: true`). All three send the checked image to the Provider and get Findings
back. `local_only` images may go only to a Provider whose base URL is on the Gateway's local-only
allowlist. The handler passes the node's Provider and its one CXRImage item to the
ModelPort; the Gateway loads the bytes through its FileResolver, checks them and returns Findings
built from a `ReaderResponse`.

Before the result is stored, the handler checks that the Reader's metadata matches what it
actually received, because Reasoning's abstention rule depends on it (DESIGN.md C2, C6):
`Findings.read_types` must be exactly `[CXRImage]`, and an `ImageTokens.read_type` and
`source_item_id` must be the input image's. Findings must say something (a summary or a finding),
and every citation and finding evidence must be the input image. A specialist that leaves `cites`
empty gets the image item id: a one-image Reader necessarily read that image. An unreadable image
is a Findings that says so, not an empty one.

Not served yet (both fail as `unsupported`, with the reason in the message):
- the own model's Encoder path (ImageTokens): for an own model that does not declare image input,
  `produces(reader_cxr, own_model)` is ImageTokens only, and the Gateway refuses it until the trained
  connector exists. An own model that declares image input produces Findings instead (2026-12-09);
- CT and MRI (`reader_ct_mri`, every Provider): 3D volumes are deferred by design.
"""

from __future__ import annotations

from medx_contracts.common import TypeName
from medx_contracts.data import CXRImage
from medx_contracts.graph import GraphNode
from medx_contracts.model_io import RunContext
from medx_contracts.nodes import takes_images
from medx_contracts.outputs import Findings, ImageTokens

from ..ports import CallBudget, FailureKind, ModelPort, NodeFailure, NodeResult
from .model import ModelHandler

CT_MRI_DEFERRED = ("CT/MRI Readers are deferred by design: 3D volumes are not served yet "
                   "(the Gateway refuses them), so this Reader does not run")
OWN_IMAGE_DEFERRED = ("the own model's image Encoder (ImageTokens) is not served yet; "
                      "use a specialist_model or an external_model that takes images")


def read_type_problems(outputs: list, image: CXRImage) -> list[str]:
    """Where a CXR Reader's outputs claim other data than the one image it received."""
    problems: list[str] = []
    for o in outputs:
        if isinstance(o, Findings):
            if o.read_types != [TypeName.CXR_IMAGE]:
                problems.append(f"{o.output_id}: read_types {[str(t) for t in o.read_types]} is not ['CXRImage']")
            if not o.summary.strip() and not o.findings:
                problems.append(f"{o.output_id}: empty reading (no summary and no findings)")
            cited = {*o.cites, *(e for f in o.findings for e in f.evidence)}
            if cited - {image.item_id}:
                problems.append(f"{o.output_id}: cites or evidence name other items than the input image")
        if isinstance(o, ImageTokens) and (o.read_type != TypeName.CXR_IMAGE or o.source_item_id != image.item_id):
            problems.append(f"{o.output_id}: read_type/source_item_id do not match the input image")
    return problems


class CXRReaderHandler:
    """Reader: CXR through the ModelPort (specialist or external Provider)."""

    def __init__(self, model: ModelPort) -> None:
        self.model = ModelHandler(model)

    async def __call__(self, node: GraphNode, ctx: RunContext, inputs: list,
                       budget: CallBudget | None = None) -> NodeResult | NodeFailure:
        images = [x for x in inputs if isinstance(x, CXRImage)]
        if len(images) != 1 or len(inputs) != 1:
            return NodeFailure(FailureKind.INVALID_INPUT,
                               f"a CXR Reader reads exactly one CXRImage, got {len(images)} of {len(inputs)} input(s)")
        (image,) = images
        res = await self.model(node, ctx, inputs, budget)
        if isinstance(res, NodeFailure):
            return res
        problems = read_type_problems(res.outputs, image)
        if problems:
            return NodeFailure(FailureKind.INVALID_OUTPUT, "; ".join(problems), call_ids=res.call_ids)
        outputs = [o.model_copy(update={"cites": [image.item_id]}) if isinstance(o, Findings) and not o.cites else o
                   for o in res.outputs]
        return NodeResult(outputs=outputs, call_ids=res.call_ids)


class OwnCXRReaderHandler:
    """Reader: CXR with an own model: Findings if its ref says it takes images, else the deferred Encoder path."""

    def __init__(self, model: ModelPort) -> None:
        self.reader = CXRReaderHandler(model)

    async def __call__(self, node: GraphNode, ctx: RunContext, inputs: list,
                       budget: CallBudget | None = None) -> NodeResult | NodeFailure:
        if not takes_images(node.provider.params):
            return await own_image_unsupported(node, ctx, inputs, budget)
        return await self.reader(node, ctx, inputs, budget)


async def own_image_unsupported(node: GraphNode, ctx: RunContext, inputs: list,
                                budget: CallBudget | None = None) -> NodeFailure:
    return NodeFailure(FailureKind.UNSUPPORTED, OWN_IMAGE_DEFERRED)


async def ct_mri_unsupported(node: GraphNode, ctx: RunContext, inputs: list,
                             budget: CallBudget | None = None) -> NodeFailure:
    return NodeFailure(FailureKind.UNSUPPORTED, CT_MRI_DEFERRED)
