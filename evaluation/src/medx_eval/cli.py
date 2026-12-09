"""Command line: `python -m medx_eval run --cases cases.jsonl --providers providers.json --out results/`."""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from medx_graph import CompileError, ExecutorConfig

from .baseline import SinglePromptArm
from .cases import load_cases
from .graph_arm import GraphArm
from .providers import GatewayModelPort, build_gateway, default_provider_names, eval_profile
from .report import write_report
from .runner import Arm, arm_name, evaluate


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="medx_eval", description="MedX Case Graph evaluation runner (System Evaluation).")
    sub = p.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="run the cases and write results.json, results.md and outcomes.jsonl")
    run.add_argument("--cases", required=True, type=Path, help="JSONL case file, one patient per line")
    run.add_argument("--providers", required=True, type=Path,
                     help="Providers file in the Model Gateway's format (gateway/src/medx_gateway/providers.json)")
    run.add_argument("--out", required=True, type=Path, help="output directory")
    run.add_argument("--mode", choices=["graph", "single-prompt", "both"], default="both")
    run.add_argument("--provider", action="append", metavar="NAME",
                     help="Provider to evaluate (repeat for a Provider swap; the first is the reference). "
                          "Default: the first own-model Provider that serves Reader: Text and Reasoning.")
    run.add_argument("--limit", type=int, help="use only the first N cases")
    run.add_argument("--seed", type=int, default=0, help="bootstrap seed (default 0)")
    run.add_argument("--n-boot", type=int, default=1000, help="bootstrap resamples (default 1000; 0 = no CIs)")
    run.add_argument("--concurrency", type=int, default=1, help="patients in flight at once (default 1)")
    run.add_argument("--no-replay", action="store_true", help="skip the Replay integrity check")
    run.add_argument("--no-cache", action="store_true", help="run every node again instead of using the Output Store")
    return p


def _progress(name: str, done: int, total: int) -> None:
    if done == total or done % max(total // 20, 1) == 0:
        print(f"{name}: {done}/{total}", file=sys.stderr)


async def _run(args: argparse.Namespace) -> int:
    cases = load_cases(args.cases, args.limit)
    gateway = build_gateway(args.providers, args.out)
    try:
        infos = {p.name: p for p in gateway.list_providers()}
        names = args.provider or default_provider_names(list(infos.values()))[:1]
        if not names:
            print("no own-model Provider serves Reader: Text and Reasoning; name one with --provider", file=sys.stderr)
            return 1
        arms: list[Arm] = []
        for name in names:
            if name not in infos:
                print(f"unknown Provider {name!r}; the file has: {sorted(infos)}", file=sys.stderr)
                return 1
            if args.mode in ("graph", "both"):
                try:
                    profile = eval_profile(f"eval-{name}", list(infos.values()), name)
                except CompileError as e:
                    print(f"Provider {name!r} cannot fill the model slots: {e}", file=sys.stderr)
                    return 1
                arms.append(GraphArm(arm_name("graph", name), name, profile, GatewayModelPort(gateway),
                                     config=ExecutorConfig(use_cache=not args.no_cache), replay=not args.no_replay))
        for name in names:
            if args.mode in ("single-prompt", "both"):
                arms.append(SinglePromptArm(arm_name("single-prompt", name), name, infos[name].ref(), gateway))
        ev = await evaluate(cases, arms, concurrency=args.concurrency, n_boot=args.n_boot, seed=args.seed,
                            progress=_progress)
    finally:
        await gateway.aclose()
    meta = {"cases": str(args.cases), "providers_file": str(args.providers), "mode": args.mode, "limit": args.limit,
            "providers": names, "concurrency": args.concurrency, "cache": not args.no_cache,
            "replay": not args.no_replay}
    paths = write_report(ev, args.out, meta)
    print("System Evaluation written:", *(f"{k}={v}" for k, v in paths.items()), sep="\n  ")
    broken = [n for n, t in ev.result.totals.items()
              if t.get("replay.graphs", 0) > min(t.get("replay.zero_calls", 0), t.get("replay.exact", 0))]
    if broken:
        print(f"Replay integrity FAILED for {broken}: see results.md", file=sys.stderr)
        return 2
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    return asyncio.run(_run(args))
