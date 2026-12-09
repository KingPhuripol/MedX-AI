"""The runner on the synthetic fixture: Case Graph arm, Single-Prompt arm, comparisons, Provider swap."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from conftest import ScriptedChat, ScriptedModel, profile_for, provider_ref, truth

from medx_eval.baseline import PROMPT_REVISION, SinglePromptArm
from medx_eval.cases import Gold
from medx_eval.graph_arm import GraphArm
from medx_eval.runner import comparison_pairs, evaluate, run_arm


def go(cases, arms, **kw):
    return asyncio.run(evaluate(cases, arms, n_boot=40, seed=1, **kw))


def graph(model, name="a", **kw) -> GraphArm:
    return GraphArm(f"graph:{name}", name, profile_for(name), model, **kw)


def baseline_replies(cases, **overrides) -> dict[str, dict]:
    """A Single-Prompt model that is right about every case (gold in, reply out), with `overrides[patient]` on top."""
    replies = {}
    for c in cases:
        g = c.gold
        replies[c.patient_id] = {"abstain": True} if g.abstain else {
            "department": g.departments[0] if g.departments else "internal_medicine",
            "red_flags": g.red_flags or [], "issues": [t.value for t in g.medication_issues or []]}
        replies[c.patient_id].update(overrides.get(c.patient_id, {}))
    return replies


def value(ev, arm, metric):
    return ev.result.arms[arm][metric].value


# ---------------------------------------------------------------- Case Graph arm


def test_the_case_graph_with_a_correct_model_scores_perfectly(cases):
    model = ScriptedModel({"*": truth(cases)})
    ev = go(cases, [graph(model)])
    m = lambda name: value(ev, "graph:a", name)
    assert m("department.accuracy") == 1.0 and m("department.macro_f1") == 1.0
    assert m("red_flag.recall") == 1.0 and m("red_flag.precision") == 1.0 and m("red_flag.patient_recall") == 1.0
    assert m("pharma.recall") == 1.0 and m("pharma.precision") == 1.0
    # p-eval-010 has no intake: the hard rule abstains and no model is called for it.
    assert m("abstention.coverage") == pytest.approx(11 / 12) and m("abstention.recall") == 1.0
    assert m("abstention.false_abstention_rate") == 0.0 and m("abstention.accuracy_on_answered") == 1.0
    ten = ev.runs["graph:a"].outcomes[9]
    assert ten.patient_id == "p-eval-010" and ten.abstained and ten.model_calls == 0
    assert not any(patient == "p-eval-010" for _, _, patient in model.calls)


def test_model_calls_are_counted_from_the_gateway_call_ids_and_the_cache_spares_t3_a_call(cases):
    model = ScriptedModel({"*": truth(cases)})
    ev = go(cases, [graph(model)])
    # 11 patients x (Reader: Text + Reasoning). T3 reuses the Reader: Text result from T1 in the same encounter.
    assert len(model.calls) == 22 and ev.result.totals["graph:a"]["cost.calls"] == 22
    assert value(ev, "graph:a", "cost.model_calls_per_patient") == pytest.approx(22 / 12)
    assert value(ev, "graph:a", "cost.wall_time_s_per_patient") > 0
    assert all(o.model_calls == 2 for o in ev.runs["graph:a"].outcomes if o.patient_id != "p-eval-010")

    no_cache = ScriptedModel({"*": truth(cases)})
    from medx_graph import ExecutorConfig
    go(cases, [graph(no_cache, config=ExecutorConfig(use_cache=False), replay=False)])
    assert len(no_cache.calls) == 22 + 3  # three patients have a T3, which now reads the intake again


def test_wrong_abstained_and_failed_answers_lower_the_metrics(cases):
    answers = {**truth(cases), "p-eval-001": "internal_medicine", "p-eval-003": "emergency"}
    model = ScriptedModel({"*": answers}, abstain={"p-eval-006"}, fail={"p-eval-007"})
    ev = go(cases, [graph(model)])
    m = lambda name: value(ev, "graph:a", name)
    assert m("department.accuracy") == pytest.approx(7 / 9)  # 11 labelled, 006 abstained, 007 failed, 2 wrong
    assert m("department.accuracy_incl_abstain") == pytest.approx(7 / 11)
    assert m("abstention.coverage") == pytest.approx(9 / 12)
    assert m("abstention.false_abstention_rate") == pytest.approx(1 / 11)
    assert m("t1.failure_rate") == pytest.approx(1 / 12)
    assert m("red_flag.recall") == 1.0  # Red-flag never waits on a model, and a failed Reasoning does not stop it
    out = {o.patient_id: o for o in ev.runs["graph:a"].outcomes}
    assert out["p-eval-007"].t1_failed and any("reasoning" in f for f in out["p-eval-007"].failures)
    assert out["p-eval-006"].abstained and not out["p-eval-006"].t1_failed


def test_only_labelled_stages_run(cases):
    t3_only = next(c for c in cases if c.patient_id == "p-eval-011")
    t3_only = t3_only.model_copy(update={"gold": Gold(medication_issues=["allergy_conflict"])})
    model = ScriptedModel({"*": {}})
    ev = go([t3_only], [graph(model)])
    assert [node for _, node, _ in model.calls] == ["read_text"]  # no Reasoning node: T1 was not asked for
    assert value(ev, "graph:a", "pharma.recall") == 1.0 and value(ev, "graph:a", "department.accuracy") is None


def test_a_stage_that_cannot_compile_is_a_failure_not_a_crash(cases):
    case = cases[0].model_copy(update={"gold": Gold(medication_issues=[])})  # no new order in the Snapshot
    ev = go([case], [graph(ScriptedModel({"*": {}}))])
    (o,) = ev.runs["graph:a"].outcomes
    assert o.t3_failed and "compile error" in o.failures[0]
    assert value(ev, "graph:a", "pharma.failure_rate") == 1.0


def test_concurrency_changes_the_time_but_not_the_results(cases):
    sequential = go(cases, [graph(ScriptedModel({"*": truth(cases)}, delay=0.005))])
    parallel = go(cases, [graph(ScriptedModel({"*": truth(cases)}, delay=0.005))], concurrency=6)

    def facts(ev):
        return [(o.patient_id, o.department, o.abstained, o.red_flags, o.issues, o.model_calls)
                for o in ev.runs["graph:a"].outcomes]

    assert facts(sequential) == facts(parallel)
    assert parallel.runs["graph:a"].elapsed_s < sequential.runs["graph:a"].elapsed_s


def test_a_patient_whose_run_raises_is_counted_as_failed(cases):
    class Boom:
        name, mode, provider, revision = "graph:x", "graph", "x", "1"

        async def run(self, case):
            if case.patient_id == "p-eval-002":
                raise RuntimeError("bug")
            return await inner.run(case)

    inner = graph(ScriptedModel({"*": truth(cases)}), replay=False)
    run = asyncio.run(run_arm(Boom(), cases))
    bad = run.outcomes[1]
    assert bad.t1_failed and bad.failures == ["error: RuntimeError"] and run.outcomes[0].department == "emergency"


def test_arm_names_must_be_unique(cases):
    model = ScriptedModel({"*": {}})
    with pytest.raises(ValueError, match="unique"):
        go(cases, [graph(model), graph(model)])


# ---------------------------------------------------------------- Single-Prompt baseline


def baseline(chat, name="a") -> SinglePromptArm:
    return SinglePromptArm(f"single-prompt:{name}", name, provider_ref(name), chat)


def test_the_baseline_asks_once_per_stage_with_the_whole_snapshot(cases):
    chat = ScriptedChat({"a": baseline_replies(cases)})
    ev = go(cases, [baseline(chat)])
    m = lambda name: value(ev, "single-prompt:a", name)
    assert m("department.accuracy") == 1.0 and m("red_flag.recall") == 1.0 and m("pharma.recall") == 1.0
    assert m("abstention.recall") == 1.0 and m("abstention.coverage") == pytest.approx(11 / 12)
    # one T1 call per patient and one T3 call for the three patients with orders
    assert len(chat.requests) == 15 and m("cost.model_calls_per_patient") == pytest.approx(15 / 12)
    assert m("replay.exact_rate") is None  # no Executor, nothing to replay

    t1 = next(r for r in chat.requests if r["patient"] == "p-eval-002" and r["stage"] == "t1")
    system, user = t1["messages"][0]["content"], t1["messages"][1]["content"]
    assert "vitals.spo2_lt_90" in system and "symptom.chest_pain" in system and "news2.score_ge_7" in system
    assert "[p-eval-002-intake]" in user and "[p-eval-002-vitals]" in user  # the whole Snapshot, by item id
    assert t1["max_calls"] == 2 and t1["prompt_revision"] == PROMPT_REVISION
    assert "prompt_version" not in t1["provider"].params  # the node prompt's revision is not claimed for this prompt
    enum = [d for d in _walk(t1["schema"]) if isinstance(d, dict) and "enum" in d]
    assert any(set(d["enum"]) == {"p-eval-002-intake", "p-eval-002-vitals"} for d in enum)  # cites limited to the ids

    t3 = next(r for r in chat.requests if r["patient"] == "p-eval-011" and r["stage"] == "t3")
    assert "[p-eval-011-orders]" in t3["messages"][1]["content"] and "allergy_conflict" in t3["messages"][0]["content"]


def _walk(node):
    yield node
    for v in (node.values() if isinstance(node, dict) else node if isinstance(node, list) else []):
        yield from _walk(v)


def test_the_baseline_has_no_hard_abstention_rule_and_is_scored_for_it(cases):
    # The model answers for p-eval-010 (no intake) instead of abstaining: the Case Graph's rule would have stopped it.
    chat = ScriptedChat({"a": baseline_replies(cases, **{"p-eval-010": {"abstain": False, "department": "emergency"}})})
    ev = go(cases, [baseline(chat)])
    assert value(ev, "single-prompt:a", "abstention.recall") == 0.0
    assert value(ev, "single-prompt:a", "abstention.coverage") == 1.0
    assert value(ev, "single-prompt:a", "abstention.accuracy_on_answered") == pytest.approx(11 / 12)


def test_baseline_mistakes_invalid_replies_and_invented_flags_are_scored(cases):
    replies = baseline_replies(cases, **{
        "p-eval-002": {"red_flags": ["vitals.spo2_lt_90"]},  # misses four flags
        "p-eval-003": {"red_flags": ["symptom.chest_pain"]},  # invents one
        "p-eval-004": {"fail": True},  # not valid JSON, so the call fails after the repair
        "p-eval-011": {"issues": []},  # misses the allergy conflict
    })
    ev = go(cases, [baseline(ScriptedChat({"a": replies}))])
    m = lambda name: value(ev, "single-prompt:a", name)
    assert m("red_flag.recall") == pytest.approx(7 / 11)  # 11 gold flags in the fixture; 4 of patient 002's missed
    assert m("red_flag.precision.symptom.chest_pain") == pytest.approx(1 / 2)
    assert m("pharma.recall.allergy_conflict") == 0.0
    assert m("t1.failure_rate") == pytest.approx(1 / 12)
    bad = ev.runs["single-prompt:a"].outcomes[3]
    assert bad.t1_failed and bad.model_calls == 1 and bad.failures == ["t1: invalid_output"]


# ---------------------------------------------------------------- comparisons


def test_graph_vs_single_prompt_and_provider_swap_pairs():
    def arm(mode, provider):
        return SimpleNamespace(name=f"{mode}:{provider}", mode=mode, provider=provider)

    arms = [arm("graph", "a"), arm("graph", "b"), arm("single-prompt", "a"), arm("single-prompt", "b")]
    assert comparison_pairs(arms) == [
        ("single-prompt:a", "graph:a"), ("single-prompt:b", "graph:b"),
        ("graph:a", "graph:b"), ("single-prompt:a", "single-prompt:b")]
    assert comparison_pairs(arms[:1]) == []


def test_case_graph_against_single_prompt_on_the_same_cases(cases):
    graph_model = ScriptedModel({"*": truth(cases)})
    chat = ScriptedChat({"a": baseline_replies(cases, **{"p-eval-001": {"department": "ent"},
                                                         "p-eval-006": {"department": "ent"}})})
    ev = go(cases, [graph(graph_model), baseline(chat)])
    assert ev.pairs == [("single-prompt:a", "graph:a")]
    d = ev.result.diffs[("single-prompt:a", "graph:a")]
    assert d["department.accuracy"].value == pytest.approx(2 / 11)  # graph 11/11, single prompt 9/11
    assert d["red_flag.recall"].value == 0.0
    assert d["cost.model_calls_per_patient"].value == pytest.approx(22 / 12 - 15 / 12)


def test_provider_swap_compares_two_configs_on_the_same_cases(cases):
    wrong = {pid: "ent" for pid in ("p-eval-001", "p-eval-002", "p-eval-005", "p-eval-009")}
    model = ScriptedModel({"a": truth(cases), "b": {**truth(cases), **wrong}})
    ev = go(cases, [graph(model, "a"), graph(model, "b")])
    assert ev.pairs == [("graph:a", "graph:b")]
    swap = ev.result.diffs[("graph:a", "graph:b")]["department.accuracy"]
    assert swap.value == pytest.approx(-4 / 11) and swap.hi <= 0
    assert {provider for provider, _, _ in model.calls} == {"a", "b"}
    assert value(ev, "graph:a", "department.accuracy") == 1.0 and value(ev, "graph:b", "department.accuracy") == \
        pytest.approx(7 / 11)
    # Red-flag is rules, so the Provider swap does not touch it.
    assert ev.result.diffs[("graph:a", "graph:b")]["red_flag.recall"].value == 0.0
