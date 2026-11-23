"""Score canonical multiple-choice answers against a frozen clinical QA panel."""

import argparse
import json
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent


def read_by_id(path):
    rows = {}
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError as error:
            raise ValueError(f"{path}:{line_number}: invalid JSON") from error
        item_id = row.get("id") if isinstance(row, dict) else None
        if not isinstance(item_id, str) or not item_id:
            raise ValueError(f"{path}:{line_number}: expected a nonempty string ID")
        if item_id in rows:
            raise ValueError(f"{path}:{line_number}: duplicate ID {item_id!r}")
        rows[item_id] = row
    return rows


def score_arm(keys, path):
    predictions = read_by_id(path)
    unknown = sorted(predictions.keys() - keys.keys())
    if unknown:
        raise ValueError(f"{path}: unknown ID {unknown[0]!r}")
    correctness = []
    invalid = 0
    for item_id, key in keys.items():
        answer = predictions.get(item_id, {}).get("answer")
        valid = isinstance(answer, str) and answer in key["options"]
        invalid += not valid
        correctness.append(int(valid and answer == key["answer"]))
    scores = np.array(correctness)
    correct = int(scores.sum())
    return scores, {
        "correct": correct,
        "accuracy": correct / len(keys),
        "invalid_or_missing": invalid,
    }


def score(key_path, before, after=None):
    keys = read_by_id(key_path)
    if not keys:
        raise ValueError(f"{key_path}: empty answer key")
    for item_id, key in keys.items():
        options = key.get("options")
        answer = key.get("answer")
        if (
            not isinstance(options, (dict, list))
            or not options
            or not all(isinstance(option, str) and len(option) == 1 and "A" <= option <= "Z" for option in options)
            or not isinstance(answer, str)
            or answer not in options
        ):
            raise ValueError(f"{key_path}: invalid options or reference answer for {item_id!r}")

    before_scores, before_result = score_arm(keys, before)
    result = {"items": len(keys), "before": before_result}
    if after is not None:
        after_scores, result["after"] = score_arm(keys, after)
        differences = after_scores - before_scores
        # Resampling item IDs is equivalent to drawing counts of losses, ties and wins.
        rng = np.random.default_rng(42)
        probabilities = np.bincount(differences + 1, minlength=3) / len(keys)
        replicates = rng.multinomial(len(keys), probabilities, size=2000)
        deltas = (replicates[:, 2] - replicates[:, 0]) / len(keys)
        result["paired_change"] = {
            "delta": float(differences.mean()),
            "ci95": np.quantile(deltas, [0.025, 0.975]).tolist(),
            "replicates": len(deltas),
        }
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", choices=["medqa-usmle-4", "medxpertqa-text", "medxpertqa-mm"])
    parser.add_argument("before", type=Path)
    parser.add_argument("--after", type=Path)
    args = parser.parse_args()
    try:
        result = score(ROOT / "keys" / (args.panel + ".jsonl"), args.before, args.after)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
