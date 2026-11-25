"""Print completion, fact fidelity and latency for one or more experiment result files."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path
from statistics import median


def fraction(values: list[bool]) -> str:
    return f"{sum(values)}/{len(values)}" if values else "—"


def seconds(values: list[float]) -> str:
    return f"{median(values):.2f} s" if values else "—"


def summarize(paths: list[Path]) -> None:
    groups: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
    for path in paths:
        records = [json.loads(line) for line in path.read_text().splitlines()]
        legacy_scoring = any("asr_facts" in record for record in records)
        for record in records:
            record.setdefault("asr_fact_scoring", legacy_scoring)
            groups[record["split"], record["variant"], record["mode"]].append(record)

    print("| Split | Input | Arm | Completed | Exact tool fields | Median first room audio | "
          "Median first TTS audio | Median ASR final | Reserved |")
    print("| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    for (split, variant, mode), rows in sorted(groups.items()):
        outcomes = [row["status"] == "ok" for row in rows]
        facts = [
            bool(row.get("asr_facts", row).get("exact_facts"))
            for row in rows
            if mode in {"typed", "cascade", "realtime", "duplex"} or row["asr_fact_scoring"]
        ]
        room = [row["first_audible_after_input_s"] for row in rows if row.get("first_audible_after_input_s") is not None]
        tts = [row["first_audio_s"] for row in rows if row.get("first_audio_s") is not None]
        asr = [row["final_after_input_s"] for row in rows if row.get("final_after_input_s") is not None]
        reserved = sum(row["reserved_usd"] for row in rows)
        print(f"| {split} | {variant} | {mode} | {fraction(outcomes)} | {fraction(facts)} | "
              f"{seconds(room)} | {seconds(tts)} | {seconds(asr)} | ${reserved:.3f} |")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path, nargs="+")
    summarize(parser.parse_args().results)
