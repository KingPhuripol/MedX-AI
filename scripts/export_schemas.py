"""Write the contract to schemas/ so non-Python code (Next.js, docs) can use it.

    uv run python scripts/export_schemas.py

Outputs:
    schemas/openapi.json             R53 API spec (generate TS types with openapi-typescript)
    schemas/patient-data-item.json   JSON Schema of the PatientDataItem union
    schemas/node-output.json         JSON Schema of the NodeOutput union
    schemas/case-graph.json          JSON Schema of CaseGraph
    schemas/node-library.json        Table 3.1 as data
    schemas/model/*.json             What the model must reply with, per node (R24; for guided decoding)
    schemas/examples/*.json          Synthetic demo journey: items, T1/T2/T3 graphs + snapshots,
                                     T1 node outputs and the nurse's confirmation
"""

import json
from pathlib import Path

from pydantic import TypeAdapter

from medx_contracts import NODE_LIBRARY, CaseGraph, NodeOutput, PatientDataItem
from medx_contracts.api import build_app
from medx_contracts.examples import (
    demo_items,
    demo_t1_confirmation,
    demo_t1_graph,
    demo_t1_outputs,
    demo_t2_graph,
    demo_t3_graph,
)
from medx_contracts.model_io import response_schema
from medx_contracts.nodes import NodeKind, ReasoningTask

OUT = Path(__file__).resolve().parent.parent / "schemas"


def _sorted_sets(obj):
    """NodeSpec fields are frozensets, whose order changes between runs. Sort them so the export is stable."""
    if isinstance(obj, dict):
        return {k: _sorted_sets(v) for k, v in obj.items()}
    if isinstance(obj, list):
        items = [_sorted_sets(v) for v in obj]
        return sorted(items) if all(isinstance(v, str) for v in items) else items
    return obj


def write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("wrote", path.relative_to(OUT.parent))


def main() -> None:
    write(OUT / "openapi.json", build_app().openapi())
    write(OUT / "patient-data-item.json", TypeAdapter(PatientDataItem).json_schema())
    write(OUT / "node-output.json", TypeAdapter(NodeOutput).json_schema())
    write(OUT / "case-graph.json", CaseGraph.model_json_schema())
    write(
        OUT / "node-library.json",
        {k.value: _sorted_sets(json.loads(v.model_dump_json())) for k, v in NODE_LIBRARY.items()},
    )
    for name, kind, task in (
        ("reader", NodeKind.READER_TEXT, None),
        ("reasoning-department", NodeKind.REASONING, ReasoningTask.DEPARTMENT),
        ("reasoning-care", NodeKind.REASONING, ReasoningTask.CARE),
        ("pharma", NodeKind.PHARMA_AGENT, None),
    ):
        write(OUT / "model" / f"{name}-response.json", response_schema(kind, task))
    write(OUT / "examples" / "demo-items.json", TypeAdapter(list[PatientDataItem]).dump_python(demo_items(), mode="json"))
    for name, build in (("t1", demo_t1_graph), ("t2", demo_t2_graph), ("t3", demo_t3_graph)):
        graph, snap = build()
        write(OUT / "examples" / f"demo-{name}-graph.json", graph.model_dump(mode="json"))
        write(OUT / "examples" / f"demo-{name}-snapshot.json", snap.model_dump(mode="json"))
    outputs = list(demo_t1_outputs().values())
    write(OUT / "examples" / "demo-t1-outputs.json", TypeAdapter(list[NodeOutput]).dump_python(outputs, mode="json"))
    write(OUT / "examples" / "demo-t1-confirmation.json", demo_t1_confirmation().model_dump(mode="json"))


if __name__ == "__main__":
    main()
