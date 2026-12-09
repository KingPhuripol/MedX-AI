"""Run arms over the cases and score them.

An arm is one way of answering the cases: the Case Graph with one Provider (`GraphArm`) or the Single-Prompt
baseline with one Provider (`SinglePromptArm`). Arms are named `<mode>:<provider>`. Every arm sees the same
cases in the same order, so the bootstrap can pair them.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from .cases import EvalCase
from .metrics import Bootstrap, bootstrap, patient_stats
from .outcome import PatientOutcome


class Arm(Protocol):
    name: str
    mode: str
    provider: str
    revision: str

    async def run(self, case: EvalCase) -> PatientOutcome: ...


@dataclass
class ArmRun:
    arm: Arm
    outcomes: list[PatientOutcome]
    elapsed_s: float
    """Wall time for the whole arm. With `concurrency` above 1 this is less than the sum of the patients' times."""


@dataclass
class Evaluation:
    cases: list[EvalCase]
    runs: dict[str, ArmRun]
    pairs: list[tuple[str, str]]
    result: Bootstrap


def arm_name(mode: str, provider: str) -> str:
    return f"{mode}:{provider}"


def failed_outcome(case: EvalCase, reason: str) -> PatientOutcome:
    """A patient whose run raised: every labelled stage counts as failed."""
    g = case.gold
    return PatientOutcome(case.patient_id, t1_failed=g.t1_labelled or g.red_flags is not None,
                          t3_failed=g.medication_issues is not None, failures=[reason])


async def run_arm(arm: Arm, cases: list[EvalCase], *, concurrency: int = 1,
                  progress: Callable[[str, int, int], None] | None = None) -> ArmRun:
    """Run one arm over every case, `concurrency` patients at a time. Results keep the case order.

    Per-patient wall time is a clean latency only at concurrency 1; above that, patients queue for the Provider.
    """
    gate = asyncio.Semaphore(concurrency)
    done = 0

    async def one(case: EvalCase) -> PatientOutcome:
        nonlocal done
        async with gate:
            try:
                outcome = await arm.run(case)
            except Exception as e:  # noqa: BLE001  a bug in one patient must not lose the others
                outcome = failed_outcome(case, f"error: {type(e).__name__}")
        done += 1
        if progress:
            progress(arm.name, done, len(cases))
        return outcome

    started = time.perf_counter()
    outcomes = await asyncio.gather(*(one(c) for c in cases))
    return ArmRun(arm, list(outcomes), time.perf_counter() - started)


def comparison_pairs(arms: list[Arm]) -> list[tuple[str, str]]:
    """(a, b) pairs to compare, b minus a:
    - Case Graph vs Single-Prompt for each Provider that has both (a = single-prompt, b = graph);
    - Provider swap: for each mode, the first Provider against each other one (a = first)."""
    by = {(a.mode, a.provider): a.name for a in arms}
    providers = list(dict.fromkeys(a.provider for a in arms))
    pairs = [(by[("single-prompt", p)], by[("graph", p)]) for p in providers
             if ("single-prompt", p) in by and ("graph", p) in by]
    for mode in ("graph", "single-prompt"):
        named = [by[(mode, p)] for p in providers if (mode, p) in by]
        pairs += [(named[0], other) for other in named[1:]]
    return pairs


async def evaluate(cases: list[EvalCase], arms: list[Arm], *, concurrency: int = 1, n_boot: int = 1000, seed: int = 0,
                   progress: Callable[[str, int, int], None] | None = None) -> Evaluation:
    names = [a.name for a in arms]
    if len(set(names)) != len(names):
        raise ValueError(f"arm names must be unique: {names}")
    runs = {}
    for arm in arms:
        runs[arm.name] = await run_arm(arm, cases, concurrency=concurrency, progress=progress)
    rows = {name: [patient_stats(c, o) for c, o in zip(cases, run.outcomes, strict=True)]
            for name, run in runs.items()}
    pairs = comparison_pairs(arms)
    return Evaluation(cases, runs, pairs, bootstrap(rows, n_boot=n_boot, seed=seed, pairs=pairs))
