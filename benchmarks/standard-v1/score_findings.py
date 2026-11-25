"""Score normalized CheXpert / CT-RATE positive finding lists against the frozen keys."""

import argparse
import json
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent


def read_jsonl(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def contributions(path, rows, labels):
    """Record one TP/FP/FN vector per row and label, including failed calls."""
    preds = read_jsonl(path)
    by_id = {r["id"]: r for r in preds}
    if len(by_id) != len(preds) or set(by_id) - {r["id"] for r in rows}:
        raise ValueError("Duplicate or unknown prediction IDs")
    counts = np.zeros((len(rows), len(labels), 3), dtype=int)
    invalid = 0
    for i, row in enumerate(rows):
        values = by_id.get(row["id"], {}).get("present")
        ok = (
            isinstance(values, list)
            and all(isinstance(v, str) and v in labels for v in values)
            and len(values) == len(set(values))
        )
        invalid += int(not ok)
        for j, label in enumerate(labels):
            gold = row["findings"][label]
            positive = label in values if ok else not gold
            counts[i, j] = (positive and gold, positive and not gold, not positive and gold)
    return counts, invalid


def f1(totals):
    tp, fp, fn = totals.T
    return np.divide(2 * tp, 2 * tp + fp + fn, out=np.full(len(tp), np.nan), where=(2 * tp + fp + fn) > 0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", choices=["chexpert-frontal", "ct-rate-v2"])
    parser.add_argument("before", type=Path)
    parser.add_argument("--after", type=Path)
    args = parser.parse_args()
    rows = read_jsonl(ROOT / "keys" / (args.panel + ".jsonl"))
    labels = list(rows[0]["findings"])
    patients = sorted({r["group"] for r in rows})
    patient_index = {patient: i for i, patient in enumerate(patients)}
    groups = [patient_index[r["group"]] for r in rows]
    result = {"items": len(rows), "patients": len(patients)}
    arms = {}
    for arm, path in (("before", args.before), ("after", args.after)):
        if path is None:
            continue
        counts, invalid = contributions(path, rows, labels)
        grouped = np.zeros((len(patients), len(labels), 3), dtype=int)
        np.add.at(grouped, groups, counts)
        arms[arm] = grouped
        scores = f1(grouped.sum(axis=0))
        result[arm] = {
            "invalid_or_missing": invalid,
            "macro_f1": float(scores.mean()),
            "per_finding": {
                label: {"f1": float(value), "positives": sum(r["findings"][label] for r in rows)}
                for label, value in zip(labels, scores)
            },
        }
    if args.after:
        rng = np.random.default_rng(42)
        deltas = []
        for _ in range(2000):
            sample = rng.integers(len(patients), size=len(patients))
            delta = (f1(arms["after"][sample].sum(axis=0)) - f1(arms["before"][sample].sum(axis=0))).mean()
            if np.isfinite(delta):
                deltas.append(delta)
        if not deltas:
            raise ValueError("All bootstrap replicates were undefined")
        result["paired_change"] = {
            "delta": result["after"]["macro_f1"] - result["before"]["macro_f1"],
            "ci95": np.quantile(deltas, [0.025, 0.975]).tolist(),
            "defined_replicates": len(deltas),
        }
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
