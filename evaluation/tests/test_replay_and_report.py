"""Replay integrity (zero Gateway calls, identical outputs) and the written report."""

from __future__ import annotations

import asyncio
import json

import pytest
from conftest import ScriptedModel, profile_for, truth
from medx_graph import ExecutorConfig

from medx_eval.graph_arm import GraphArm
from medx_eval.report import LABEL, write_report
from medx_eval.runner import evaluate


def go(cases, arms, **kw):
    return asyncio.run(evaluate(cases, arms, n_boot=30, seed=1, **kw))


def test_replay_makes_no_model_calls_and_reproduces_every_output(cases):
    model = ScriptedModel({"*": truth(cases)})
    arm = GraphArm("graph:a", "a", profile_for("a"), model)
    ev = go(cases, [arm])
    assert len(model.calls) == 22  # the 22 live calls; Replay added none (it uses a port that must not be called)
    graphs = sum(o.replay["graphs"] for o in ev.runs["graph:a"].outcomes if o.replay)
    assert graphs == 15  # 12 T1 graphs + 3 T3 graphs
    assert ev.result.totals["graph:a"]["replay.zero_calls"] == graphs
    assert ev.result.totals["graph:a"]["replay.exact"] == graphs
    assert ev.result.arms["graph:a"]["replay.zero_call_rate"].value == 1.0


def test_replay_that_would_call_the_model_is_reported_as_broken(cases, monkeypatch):
    # Break Replay on purpose: the replayed graph may not use the Output Store, so it has to call the port.
    # The check must report that, not pass because the replay port quietly returns nothing.
    from medx_eval import graph_arm

    real = graph_arm.execute

    async def no_cache_on_replay(graph_id, store, registry, config=None):
        return await real(graph_id, store, registry, config=ExecutorConfig(use_cache=not graph_id.endswith("-replay")))

    monkeypatch.setattr(graph_arm, "execute", no_cache_on_replay)
    arm = GraphArm("graph:a", "a", profile_for("a"), ScriptedModel({"*": truth(cases)}))
    ev = go(cases[:3], [arm])
    assert ev.result.arms["graph:a"]["replay.zero_call_rate"].value == 0.0
    assert ev.result.arms["graph:a"]["replay.exact_rate"].value == 0.0


def test_replay_can_be_turned_off(cases):
    arm = GraphArm("graph:a", "a", profile_for("a"), ScriptedModel({"*": truth(cases)}), replay=False)
    ev = go(cases[:3], [arm])
    assert all(o.replay is None for o in ev.runs["graph:a"].outcomes)
    assert ev.result.arms["graph:a"]["replay.zero_call_rate"].value is None


def test_the_report_files_say_system_evaluation_and_carry_the_cis(cases, tmp_path):
    model = ScriptedModel({"a": truth(cases), "b": {**truth(cases), "p-eval-001": "ent"}})
    ev = go(cases, [GraphArm("graph:a", "a", profile_for("a"), model),
                    GraphArm("graph:b", "b", profile_for("b"), model)])
    paths = write_report(ev, tmp_path, {"cases": "fixture"})
    assert {p.name for p in paths.values()} == {"results.json", "results.md", "outcomes.jsonl"}

    data = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))
    assert data["label"] == LABEL == "System Evaluation"
    assert data["config"]["bootstrap"] == {"resamples": 30, "seed": 1, "level": 0.95, "unit": "patient"}
    assert data["config"]["patients"] == 12 and data["config"]["cases"] == "fixture"
    acc = data["arms"]["graph:b"]["metrics"]["department.accuracy"]
    assert acc["value"] == pytest.approx(10 / 11) and acc["ci_lo"] <= acc["value"] <= acc["ci_hi"]
    assert data["arms"]["graph:a"]["counts"]["cost.patients"] == 12
    (cmp,) = data["comparisons"]
    assert (cmp["a"], cmp["b"]) == ("graph:a", "graph:b")
    assert cmp["kind"] == "provider_swap" and cmp["difference"] == "b minus a"
    assert cmp["metrics"]["department.accuracy"]["diff"] == pytest.approx(-1 / 11)

    md = (tmp_path / "results.md").read_text(encoding="utf-8")
    assert md.splitlines()[0].startswith("# System Evaluation") and "No expert review" in md
    assert "## Provider swap: graph:b minus graph:a" in md
    assert "| department.accuracy | 1.000 [" in md  # a value with its interval

    rows = [json.loads(x) for x in (tmp_path / "outcomes.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 24 and {r["arm"] for r in rows} == {"graph:a", "graph:b"}
