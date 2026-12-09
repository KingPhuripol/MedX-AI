"""Results files: `results.json`, `results.md` (a Markdown table) and `outcomes.jsonl` (one row per patient and arm).

Every report says "System Evaluation": the answers are scored by script against gold labels, with no expert review.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from medx_contracts.common import CONTRACT_VERSION
from medx_graph.nodes import pharma, red_flag

from .metrics import Estimate
from .runner import Evaluation

LABEL = "System Evaluation"
NOTE = "Scored by script against gold labels. No expert review."

SECTIONS = [
    ("department.", "T1 department"), ("abstention.", "Abstention"), ("t1.", "T1"),
    ("red_flag.", "Red-flag"), ("pharma.", "T3 Pharma issues"), ("cost.", "Cost"), ("replay.", "Replay"),
]


def _est(e: Estimate, key: str = "value") -> dict[str, float | None]:
    return {key: e.value, "ci_lo": e.lo, "ci_hi": e.hi}


def to_json(ev: Evaluation, meta: dict[str, Any]) -> dict[str, Any]:
    res = ev.result
    return {
        "label": LABEL,
        "note": NOTE,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "config": {
            **meta, "patients": res.n_patients, "bootstrap": {"resamples": res.n_boot, "seed": res.seed,
                                                              "level": 0.95, "unit": "patient"},
            "versions": {"contract": CONTRACT_VERSION, "red_flag_rules": red_flag.RULE_SET_VERSION,
                         "pharma_rules": pharma.RULES_VERSION},
        },
        "arms": {
            name: {
                "mode": run.arm.mode, "provider": run.arm.provider, "revision": run.arm.revision,
                "elapsed_s": round(run.elapsed_s, 3),
                "metrics": {m: _est(e) for m, e in res.arms[name].items()},
                "counts": res.totals[name],
            }
            for name, run in ev.runs.items()
        },
        "comparisons": [
            {"a": a, "b": b, "kind": _kind(ev, a, b), "difference": "b minus a",
             "metrics": {m: _est(e, "diff") for m, e in res.diffs[(a, b)].items()}}
            for a, b in ev.pairs
        ],
    }


def _kind(ev: Evaluation, a: str, b: str) -> str:
    return "provider_swap" if ev.runs[a].arm.mode == ev.runs[b].arm.mode else "graph_vs_single_prompt"


def _fmt(e: Estimate, signed: bool = False) -> str:
    if e.value is None:
        return "n/a"
    spec = "+.3f" if signed else ".3f"
    text = format(e.value, spec)
    return text if e.lo is None else f"{text} [{format(e.lo, spec)}, {format(e.hi, spec)}]"


def _section(metric: str) -> str:
    return next(title for prefix, title in SECTIONS if metric.startswith(prefix))


def to_markdown(ev: Evaluation, meta: dict[str, Any]) -> str:
    res = ev.result
    names = list(ev.runs)
    lines = [
        f"# {LABEL}: Case Graph",
        "",
        (f"**{LABEL}.** {NOTE} {res.n_patients} patients. Each value has a patient-level bootstrap 95% CI "
         f"({res.n_boot} resamples, seed {res.seed}). Cases: `{meta.get('cases', '?')}`."),
        "",
        "## Arms",
        "",
        "| Arm | Mode | Provider | Revision | Wall time (s) |",
        "|---|---|---|---|---|",
        *[f"| {n} | {r.arm.mode} | {r.arm.provider} | {r.arm.revision} | {r.elapsed_s:.1f} |"
          for n, r in ev.runs.items()],
        "",
        "## Metrics",
        "",
        "| Metric | " + " | ".join(names) + " |",
        "|---|" + "---|" * len(names),
    ]
    shown = [m for m in res.arms[names[0]] if any(res.arms[n][m].value is not None for n in names)]
    current = None
    for m in shown:
        if (section := _section(m)) != current:
            current = section
            lines.append(f"| **{section}** |" + " |" * len(names))
        lines.append(f"| {m} | " + " | ".join(_fmt(res.arms[n][m]) for n in names) + " |")
    for a, b in ev.pairs:
        what = "Provider swap" if _kind(ev, a, b) == "provider_swap" else "Case Graph vs Single-Prompt"
        lines += ["", f"## {what}: {b} minus {a}", "", f"| Metric | {a} | {b} | {b} minus {a} |", "|---|---|---|---|"]
        for m in res.diffs[(a, b)]:
            d = res.diffs[(a, b)][m]
            if d.value is not None:
                lines.append(f"| {m} | {_fmt(res.arms[a][m])} | {_fmt(res.arms[b][m])} | {_fmt(d, signed=True)} |")
    return "\n".join(lines) + "\n"


def write_report(ev: Evaluation, out_dir: Path | str, meta: dict[str, Any]) -> dict[str, Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    paths = {"json": out / "results.json", "markdown": out / "results.md", "outcomes": out / "outcomes.jsonl"}
    paths["json"].write_text(json.dumps(to_json(ev, meta), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    paths["markdown"].write_text(to_markdown(ev, meta), encoding="utf-8")
    with paths["outcomes"].open("w", encoding="utf-8") as f:
        for name, run in ev.runs.items():
            for o in run.outcomes:
                f.write(json.dumps({"arm": name, **o.to_dict()}, ensure_ascii=False) + "\n")
    return paths
