"""Metrics and patient-level bootstrap confidence intervals.

Every metric is a function of per-patient counts. `patient_stats()` turns one patient's outcome and gold
into counts (true positives, answered cases, model calls, ...); a metric is a ratio or a mean of the
column sums. That makes the bootstrap cheap and exact: draw patients with replacement, add up their
count rows, and evaluate every metric on the sums. The draw is seeded, and the same draw is used for
every arm, so differences between arms (Case Graph vs Single-Prompt, Provider A vs B) get paired CIs.

What each metric computes is listed in evaluation/README.md.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass

import numpy as np
from medx_contracts.outputs import MedicationIssueType

from .cases import EvalCase
from .outcome import PatientOutcome

Metric = Callable[[Mapping[str, float]], float | None]
NOT_CHECKED = MedicationIssueType.NOT_CHECKED.value


# ---------------------------------------------------------------- per-patient counts


def patient_stats(case: EvalCase, out: PatientOutcome) -> dict[str, float]:
    """One patient's counts. Only the stages the gold labels are counted."""
    g = case.gold
    s: Counter[str] = Counter()
    s["cost.patients"] = 1
    s["cost.calls"] = out.model_calls
    s["cost.wall_s"] = out.wall_s

    if g.t1_labelled:
        answered = out.department is not None
        s["t1.n"] += 1
        s["t1.answered"] += answered
        s["t1.failed"] += out.t1_failed
        s["t1.answered_correct"] += answered and not g.abstain and out.department in g.departments
        if g.abstain:
            s["abs.expected"] += 1
            s["abs.expected_hit"] += out.abstained
        else:
            s["abs.answerable"] += 1
            s["abs.answerable_abstained"] += out.abstained
            s["dept.labelled"] += 1
            main = g.departments[0]
            if answered:
                right = out.department in g.departments
                s["dept.answered"] += 1
                s["dept.correct"] += right
                if right:
                    s[f"dept.tp.{main}"] += 1
                else:
                    s[f"dept.fp.{out.department}"] += 1
                    s[f"dept.fn.{main}"] += 1
            else:
                # An abstained or failed gold patient is a miss for its department, so macro-F1 can't
                # improve by abstaining.
                s[f"dept.fn.{main}"] += 1

    if g.red_flags is not None:
        gold, got = set(g.red_flags), set(out.red_flags or [])
        s["rf.n"] += 1
        s["rf.patients_with_gold"] += bool(gold)
        s["rf.patients_all_found"] += bool(gold) and gold <= got
        for flag in gold | got:
            tp, fp, fn = flag in gold and flag in got, flag in got - gold, flag in gold - got
            for k, v in (("tp", tp), ("fp", fp), ("fn", fn)):
                s[f"rf.{k}"] += v
                s[f"rf.{k}.{flag}"] += v

    if g.medication_issues is not None:
        gold_c = Counter(t.value for t in g.medication_issues if t.value != NOT_CHECKED)
        got_c = Counter(t for t in (out.issues or []) if t != NOT_CHECKED)
        s["ph.n"] += 1
        s["ph.failed"] += out.t3_failed
        for t in gold_c.keys() | got_c.keys():
            tp, fp, fn = min(gold_c[t], got_c[t]), max(got_c[t] - gold_c[t], 0), max(gold_c[t] - got_c[t], 0)
            for k, v in (("tp", tp), ("fp", fp), ("fn", fn)):
                s[f"ph.{k}"] += v
                s[f"ph.{k}.{t}"] += v

    if out.replay:
        s["replay.graphs"] += out.replay["graphs"]
        s["replay.zero_calls"] += out.replay["zero_calls"]
        s["replay.exact"] += out.replay["exact"]
    return {k: float(v) for k, v in s.items()}


# ---------------------------------------------------------------- metric definitions


def _ratio(num: str, den: str) -> Metric:
    return lambda t: t[num] / t[den] if t[den] else None


def _precision(prefix: str, suffix: str = "") -> Metric:
    tp, fp = f"{prefix}.tp{suffix}", f"{prefix}.fp{suffix}"
    return lambda t: t[tp] / (t[tp] + t[fp]) if t[tp] + t[fp] else None


def _recall(prefix: str, suffix: str = "") -> Metric:
    tp, fn = f"{prefix}.tp{suffix}", f"{prefix}.fn{suffix}"
    return lambda t: t[tp] / (t[tp] + t[fn]) if t[tp] + t[fn] else None


def _f1(label: str) -> Metric:
    def f1(t: Mapping[str, float]) -> float | None:
        tp, fp, fn = t[f"dept.tp.{label}"], t[f"dept.fp.{label}"], t[f"dept.fn.{label}"]
        return 2 * tp / (2 * tp + fp + fn) if 2 * tp + fp + fn else None

    return f1


def _suffixes(cols: list[str], prefix: str) -> list[str]:
    return sorted({c[len(prefix):] for c in cols if c.startswith(prefix)})


def build_metrics(cols: list[str]) -> dict[str, Metric]:
    """Every metric, in report order. Per-label metrics exist for each label seen in the data."""
    labels = sorted({*_suffixes(cols, "dept.tp."), *_suffixes(cols, "dept.fp."), *_suffixes(cols, "dept.fn.")})
    flags = sorted({*_suffixes(cols, "rf.tp."), *_suffixes(cols, "rf.fp."), *_suffixes(cols, "rf.fn.")})
    types = sorted({*_suffixes(cols, "ph.tp."), *_suffixes(cols, "ph.fp."), *_suffixes(cols, "ph.fn.")})

    def macro_f1(t: Mapping[str, float]) -> float | None:
        scores = [v for v in (_f1(label)(t) for label in labels) if v is not None]
        return sum(scores) / len(scores) if scores else None

    m: dict[str, Metric] = {
        "department.accuracy": _ratio("dept.correct", "dept.answered"),
        "department.macro_f1": macro_f1,
        "department.accuracy_incl_abstain": _ratio("dept.correct", "dept.labelled"),
        **{f"department.f1.{label}": _f1(label) for label in labels},
        "abstention.coverage": _ratio("t1.answered", "t1.n"),
        "abstention.accuracy_on_answered": _ratio("t1.answered_correct", "t1.answered"),
        "abstention.recall": _ratio("abs.expected_hit", "abs.expected"),
        "abstention.false_abstention_rate": _ratio("abs.answerable_abstained", "abs.answerable"),
        "t1.failure_rate": _ratio("t1.failed", "t1.n"),
        "red_flag.recall": _recall("rf"),
        "red_flag.precision": _precision("rf"),
        "red_flag.patient_recall": _ratio("rf.patients_all_found", "rf.patients_with_gold"),
        **{f"red_flag.recall.{f}": _recall("rf", f".{f}") for f in flags},
        **{f"red_flag.precision.{f}": _precision("rf", f".{f}") for f in flags},
        "pharma.recall": _recall("ph"),
        "pharma.precision": _precision("ph"),
        **{f"pharma.recall.{t}": _recall("ph", f".{t}") for t in types},
        **{f"pharma.precision.{t}": _precision("ph", f".{t}") for t in types},
        "pharma.failure_rate": _ratio("ph.failed", "ph.n"),
        "cost.model_calls_per_patient": _ratio("cost.calls", "cost.patients"),
        "cost.wall_time_s_per_patient": _ratio("cost.wall_s", "cost.patients"),
        "replay.zero_call_rate": _ratio("replay.zero_calls", "replay.graphs"),
        "replay.exact_rate": _ratio("replay.exact", "replay.graphs"),
    }
    return m


# ---------------------------------------------------------------- bootstrap


@dataclass(frozen=True)
class Estimate:
    value: float | None
    lo: float | None = None
    hi: float | None = None


@dataclass
class Bootstrap:
    arms: dict[str, dict[str, Estimate]]
    """arm -> metric -> estimate on all patients, with a percentile CI over the resamples."""
    diffs: dict[tuple[str, str], dict[str, Estimate]]
    """(a, b) -> metric -> b minus a, on all patients, with a paired CI."""
    totals: dict[str, dict[str, float]]
    """arm -> column -> sum over patients (the counts behind the metrics)."""
    n_patients: int
    n_boot: int
    seed: int
    cols: list[str]


def stat_matrix(rows: list[dict[str, float]], cols: list[str]) -> np.ndarray:
    index = {c: i for i, c in enumerate(cols)}
    x = np.zeros((len(rows), len(cols)))
    for r, row in enumerate(rows):
        for k, v in row.items():
            x[r, index[k]] = v
    return x


def _eval(metrics: Mapping[str, Metric], cols: list[str], totals: np.ndarray) -> dict[str, float | None]:
    t: defaultdict[str, float] = defaultdict(float, zip(cols, totals.tolist(), strict=True))
    return {name: fn(t) for name, fn in metrics.items()}


def _interval(draws: list[float | None], level: float) -> tuple[float | None, float | None]:
    valid = [d for d in draws if d is not None]
    if not valid:
        return None, None
    tail = (1 - level) / 2 * 100
    lo, hi = np.percentile(valid, [tail, 100 - tail])
    return float(lo), float(hi)


def bootstrap(rows_by_arm: dict[str, list[dict[str, float]]], *, n_boot: int = 1000, seed: int = 0,
              pairs: list[tuple[str, str]] | None = None, level: float = 0.95) -> Bootstrap:
    """Metrics for each arm, with patient-level percentile CIs.

    `rows_by_arm[arm]` holds one `patient_stats()` dict per patient, in the same patient order for every
    arm. Each resample draws n patients with replacement and uses the same draw for every arm. `pairs`
    lists (a, b) arms to compare: the difference b - a is computed per resample, so its CI is paired.
    """
    sizes = {len(rows) for rows in rows_by_arm.values()}
    if len(sizes) != 1 or 0 in sizes:
        raise ValueError("every arm needs the same, non-zero number of patients")
    n = sizes.pop()
    cols = sorted({k for rows in rows_by_arm.values() for row in rows for k in row})
    metrics = build_metrics(cols)
    x = {arm: stat_matrix(rows, cols) for arm, rows in rows_by_arm.items()}
    pairs = pairs or []
    for a, b in pairs:
        if a not in x or b not in x:
            raise ValueError(f"unknown arm in pair ({a!r}, {b!r})")

    point = {arm: _eval(metrics, cols, m.sum(axis=0)) for arm, m in x.items()}
    draws: dict[str, dict[str, list[float | None]]] = {arm: {name: [] for name in metrics} for arm in x}
    diff_draws: dict[tuple[str, str], dict[str, list[float | None]]] = {p: {name: [] for name in metrics} for p in pairs}
    rng = np.random.default_rng(seed)
    for _ in range(n_boot):
        weights = np.bincount(rng.integers(0, n, size=n), minlength=n).astype(float)
        sampled = {arm: _eval(metrics, cols, weights @ m) for arm, m in x.items()}
        for arm, values in sampled.items():
            for name, v in values.items():
                draws[arm][name].append(v)
        for a, b in pairs:
            for name in metrics:
                va, vb = sampled[a][name], sampled[b][name]
                diff_draws[(a, b)][name].append(None if va is None or vb is None else vb - va)

    def estimate(value: float | None, ds: list[float | None]) -> Estimate:
        lo, hi = _interval(ds, level) if n_boot else (None, None)
        return Estimate(value, lo, hi)

    arms = {arm: {name: estimate(point[arm][name], draws[arm][name]) for name in metrics} for arm in x}
    diffs = {}
    for a, b in pairs:
        diffs[(a, b)] = {
            name: estimate(None if point[a][name] is None or point[b][name] is None
                           else point[b][name] - point[a][name], diff_draws[(a, b)][name])
            for name in metrics
        }
    totals = {arm: dict(zip(cols, m.sum(axis=0).tolist(), strict=True)) for arm, m in x.items()}
    return Bootstrap(arms=arms, diffs=diffs, totals=totals, n_patients=n, n_boot=n_boot, seed=seed, cols=cols)
