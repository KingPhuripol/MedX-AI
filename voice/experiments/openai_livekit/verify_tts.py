"""Back-transcribe generated lab WAVs and score their recovered facts."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import uuid
from pathlib import Path

from fixtures import load_cases, read_wav
from livekit.agents.utils import http_context
from openai import AsyncOpenAI
from run import DEFAULT_OUTPUT, MODES, reserve
from voice import REST, speech_to_text, typed_agent


async def verify(source: Path, execute: bool) -> None:
    source = source.resolve()
    if source.parent.parent != DEFAULT_OUTPUT or source.name != "results.jsonl":
        raise SystemExit("Choose a generated lab results.jsonl")
    cases = {case.id: case for case in load_cases()}
    rows = [json.loads(line) for line in source.read_text().splitlines()]
    rows = [row for row in rows if row["mode"].startswith("tts-") and row["status"] == "ok" and row["audio"]]
    amount = MODES["stt-transcribe"] + MODES["typed"]
    print(f"{len(rows)} clips, reservation ${len(rows) * amount / 1000:.3f}", flush=True)
    if not execute:
        return
    run_id = "tts-readback-" + uuid.uuid4().hex[:6]
    result_path = source.with_name(run_id + ".jsonl")
    async with http_context.open(), AsyncOpenAI(
        api_key=os.environ["OPENAI_API_KEY"], base_url=REST, max_retries=0, timeout=15,
    ) as client:
        for row in rows:
            case = cases[row["case"]]
            sample = source.parent / Path(row["audio"]).name
            pcm = read_wav(sample)
            if not reserve(DEFAULT_OUTPUT / "reservations.sqlite3", run_id, "tts", case.id,
                           "stt-transcribe", "readback", amount):
                raise SystemExit("TTS reservation ceiling reached")
            try:
                async with asyncio.timeout(35):
                    result = await speech_to_text(case, "stt-transcribe", client, pcm)
            except Exception as error:  # noqa: BLE001 - record the failing clip and finish the batch.
                result = {"status": "error", "error": type(error).__name__}
            if result["status"] == "ok":
                try:
                    async with asyncio.timeout(20):
                        result["facts"] = await typed_agent(case, client, text=result["transcript"])
                except Exception as error:  # noqa: BLE001 - keep the ASR transcript if scoring fails.
                    result["facts"] = {"status": "error", "error": type(error).__name__}
            record = {"case": case.id, "language": case.language, "mode": row["mode"], "clip": sample.name,
                      "reserved_usd": amount / 1000, **result}
            with result_path.open("a") as file:
                file.write(json.dumps(record, ensure_ascii=False) + "\n")
            print(case.id, row["mode"], result["status"], flush=True)
    print(result_path, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--execute", action="store_true")
    opts = parser.parse_args()
    asyncio.run(verify(opts.source, opts.execute))
