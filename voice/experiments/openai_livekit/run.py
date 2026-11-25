"""Run the synthetic MedX LiveKit experiment with an on-disk reservation ledger."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import sqlite3
import time
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fixtures import RATE, Case, load_cases, make_fixture, read_wav, write_wav

BANGKOK = ZoneInfo("Asia/Bangkok")
MODES = {
    "stt-mini": 5, "stt-transcribe": 5, "stt-live": 15,
    "tts-marin": 20, "tts-cedar": 20, "tts-realtime": 50, "typed": 20,
    "cascade": 60, "realtime": 280, "duplex": 180,
}  # Conservative reservations in mills (USD/1,000), not invoiced cost.
PHASES = {"smoke": 2000, "asr": 4000, "tts": 4000, "dialogue": 10_000, "stress": 9000, "confirm": 11_000}
ROOM_MODES = {"cascade", "realtime", "duplex"}
DEFAULT_OUTPUT = Path(__file__).resolve().parents[4] / "outputs" / "medx-openai-livekit-20261123"
CORRECTION = Case(
    "barge-correction-en", "smoke",
    [("en", "Correction. I take metformin two hundred and fifty milligrams, and I am not allergic to aspirin.")],
    ["metformin", 250, "aspirin", "denied"],
)
PAUSE_PARTS = (
    Case("pause-before", "smoke", [("en", "I take metformin five hundred milligrams, and I am allergic to")], []),
    Case("pause-after", "smoke", [("en", "aspirin.")], []),
)


def reserve(path: Path, run_id: str, phase: str, case_id: str, mode: str, variant: str, amount: int) -> bool:
    with sqlite3.connect(path, timeout=10) as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS reservations(
                id INTEGER PRIMARY KEY, run_id TEXT, phase TEXT, time TEXT, case_id TEXT,
                mode TEXT, variant TEXT, mills INTEGER NOT NULL
            )
        """)
        db.execute("BEGIN IMMEDIATE")
        total, phase_total = db.execute(
            "SELECT coalesce(sum(mills),0), coalesce(sum(CASE WHEN phase=? THEN mills END),0) FROM reservations",
            (phase,),
        ).fetchone()
        if total + amount > sum(PHASES.values()) or phase_total + amount > PHASES[phase]:
            return False
        db.execute(
            "INSERT INTO reservations(run_id, phase, time, case_id, mode, variant, mills) VALUES (?,?,?,?,?,?,?)",
            (run_id, phase, datetime.now(BANGKOK).isoformat(), case_id, mode, variant, amount),
        )
    return True


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--modes", nargs="+", choices=MODES, default=list(MODES))
    parser.add_argument("--split", choices=["smoke", "dev", "holdout"], default="smoke")
    parser.add_argument("--phase", choices=PHASES, default="smoke")
    parser.add_argument("--variant", choices=["clean", "noise"], default="clean")
    parser.add_argument("--case", action="append", help="Restrict the selected split to a fixture ID. Repeatable.")
    parser.add_argument("--repeat", type=int, choices=range(1, 4), default=1)
    parser.add_argument("--score-asr-facts", action="store_true", help="Run the same typed tool after each ASR arm.")
    parser.add_argument("--barge-in", action="store_true", help="Interrupt the English smoke reply with a correction.")
    parser.add_argument("--mid-pause", action="store_true", help="Insert a 950 ms pause in the English smoke utterance.")
    parser.add_argument("--fixtures-only", action="store_true")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--execute", action="store_true", help="Permit API calls. Otherwise prints the plan.")
    args = parser.parse_args()
    if (args.split == "holdout") != (args.phase == "confirm"):
        parser.error("Use --split holdout together with --phase confirm")
    if args.fixtures_only and args.execute:
        parser.error("Choose --fixtures-only or --execute")
    if args.score_asr_facts and any(not mode.startswith("stt-") for mode in args.modes):
        parser.error("--score-asr-facts requires only stt-* modes")
    if args.barge_in and args.mid_pause:
        parser.error("Choose either --barge-in or --mid-pause")
    if args.barge_in or args.mid_pause:
        if (args.phase, args.case, args.variant) != ("stress", ["en-dose"], "clean"):
            parser.error("Turn probes require --phase stress --case en-dose and clean audio")
        if not set(args.modes) <= ROOM_MODES:
            parser.error("Turn probes require room modes")
    return args


async def run(args: argparse.Namespace) -> None:
    cases = [case for case in load_cases() if case.split == args.split and (not args.case or case.id in args.case)]
    if not cases or (args.case and set(args.case) != {case.id for case in cases}):
        raise SystemExit("One or more fixture IDs are outside the selected split")
    if len(set(args.modes)) != len(args.modes):
        raise SystemExit("List each mode once. Use --repeat for replications.")
    extra = MODES["typed"] if args.score_asr_facts else 0
    estimate = sum(MODES[mode] + extra for mode in args.modes) * len(cases) * args.repeat / 1000
    variant = "barge-in" if args.barge_in else "mid-pause" if args.mid_pause else args.variant
    print(f"{args.split}/{variant}: {len(cases)} cases × {len(args.modes)} modes × {args.repeat}; "
          f"reservation ${estimate:.3f}", flush=True)

    if not args.execute and not args.fixtures_only:
        return
    if args.fixtures_only:
        for case in cases:
            print(make_fixture(case, args.output / "fixtures", args.variant))
        return
    if not os.getenv("OPENAI_API_KEY"):
        raise SystemExit("OPENAI_API_KEY is required")
    if ROOM_MODES.intersection(args.modes):
        if any(not os.getenv(key) for key in ("MEDX_LAB_LIVEKIT_KEY", "MEDX_LAB_LIVEKIT_SECRET")):
            raise SystemExit("Dedicated loopback LiveKit credentials are required for room modes")
        _, writer = await asyncio.open_connection("127.0.0.1", 17880)
        writer.close()
        await writer.wait_closed()

    from livekit.agents.utils import http_context
    from openai import AsyncOpenAI
    from voice import MODELS, REST, realtime_readback, room_agent, speech_to_text, text_to_speech, typed_agent

    # One shared authority for all runs from this checkout, including output overrides.
    DEFAULT_OUTPUT.mkdir(parents=True, exist_ok=True)
    ledger = DEFAULT_OUTPUT / "reservations.sqlite3"
    run_id = datetime.now(BANGKOK).strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    run_dir = args.output / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    results = run_dir / "results.jsonl"
    correction = make_fixture(CORRECTION, args.output / "fixtures", "clean") if args.barge_in else None
    interruption = (CORRECTION, read_wav(correction)) if correction else None
    sources = ("run.py", "voice.py", "fixtures.py", "cases.json")
    implementation = hashlib.sha256(
        b"\0".join(Path(__file__).with_name(name).read_bytes() for name in sources)
    ).hexdigest()
    async with http_context.open(), AsyncOpenAI(
        api_key=os.environ["OPENAI_API_KEY"], base_url=REST, max_retries=0, timeout=15,
    ) as client:
        for case in cases:
            fixture = make_fixture(case, args.output / "fixtures", args.variant)
            pcm = read_wav(fixture)
            pause_resume_s = None
            if args.mid_pause:
                before, after = [
                    read_wav(make_fixture(part, args.output / "fixtures", "clean")) for part in PAUSE_PARTS
                ]
                silence = bytes(2 * round(0.95 * RATE))
                pcm = before + silence + after
                pause_resume_s = (len(before) + len(silence)) / (2 * RATE)
                fixture = args.output / "fixtures" / f"mid-pause-{hashlib.sha256(pcm).hexdigest()[:12]}.wav"
                write_wav(fixture, pcm)
            seconds = len(pcm) / (2 * RATE)
            if not 0 < seconds <= 20 or len(case.text) > 300:
                raise SystemExit(f"{case.id} exceeds the lab input limits")
            digest = hashlib.sha256(fixture.read_bytes()).hexdigest()
            for mode in args.modes:
                for attempt in range(1, args.repeat + 1):
                    amount = MODES[mode] + extra
                    if not reserve(ledger, run_id, args.phase, case.id, mode, variant, amount):
                        raise SystemExit(f"Reservation ceiling reached. Partial results are in {results}")
                    output = run_dir / f"{case.id}-{mode}-{attempt}.wav"
                    start = time.perf_counter()
                    try:
                        async with asyncio.timeout(42):
                            if mode.startswith("stt-"):
                                result = await speech_to_text(case, mode, client, pcm)
                            elif mode == "tts-realtime":
                                result = await realtime_readback(case, output)
                            elif mode.startswith("tts-"):
                                result = await text_to_speech(case, mode, client, output)
                            elif mode == "typed":
                                result = await typed_agent(case, client)
                            else:
                                result = await room_agent(
                                    case, mode, client, pcm, output,
                                    interruption=interruption, pause_resume_s=pause_resume_s,
                                )
                    except Exception as error:  # noqa: BLE001 - preserve the other arms after a failed case.
                        result = {"status": "error", "error": type(error).__name__, "detail": str(error)[:350]}
                    if args.score_asr_facts and result["status"] == "ok":
                        try:
                            async with asyncio.timeout(20):
                                result["asr_facts"] = await typed_agent(case, client, text=result["transcript"])
                        except Exception as error:  # noqa: BLE001 - keep the ASR result if scoring fails.
                            result["asr_facts"] = {"status": "error", "error": type(error).__name__}
                    record = {
                        "phase": args.phase, "split": case.split, "case": case.id, "language": case.language,
                        "variant": variant, "mode": mode, "model": MODELS[mode], "attempt": attempt,
                        "implementation_sha256": implementation, "asr_fact_scoring": args.score_asr_facts,
                        "correction_fixture": correction.name if correction else None,
                        "fixture": fixture.name, "fixture_sha256": digest, "input_audio_s": seconds,
                        "elapsed_s": time.perf_counter() - start, "reserved_usd": amount / 1000, **result,
                    }
                    with results.open("a") as stream:
                        stream.write(json.dumps(record, ensure_ascii=False) + "\n")
                    print(case.id, mode, result["status"], f"{record['elapsed_s']:.2f}s", flush=True)
    print(results, flush=True)


if __name__ == "__main__":
    logging.basicConfig(level=logging.ERROR)
    asyncio.run(run(parse_args()))
