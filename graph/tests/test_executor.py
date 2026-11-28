"""Executor (S1-R66) with the in-memory RunStore (S1-R67) and a fake ModelPort. No network, no DB."""

from __future__ import annotations

import asyncio

from conftest import EXT_TEXT, EXT_VISION, FakeModel, cxr, identity, items_t1, profile_with, setup_graph, snap
from medx_contracts import examples as ex
from medx_contracts.api import EventType, RegenerateRequest
from medx_contracts.common import TypeName
from medx_contracts.graph import GraphStatus, NodeStatus
from medx_contracts.nodes import NodeKind, ProviderKind
from medx_contracts.outputs import Abstention, Alerts, Findings

from medx_graph import (
    CacheScope,
    ExecutorConfig,
    FailureKind,
    NodeFailure,
    NodeResult,
    Stage,
    compile_regeneration,
    execute,
    t1_registry,
)
from medx_graph.nodes import ModelHandler

S = NodeStatus


def run(store, model, graph_id="g1", runner=None, **config):
    return asyncio.run(execute(graph_id, store, runner or t1_registry(model), config=ExecutorConfig(**config)))


def statuses(store, graph_id="g1"):
    graph, _ = store.graphs[graph_id]
    return {n.node_id: store.run(graph_id, n.node_id).status for n in graph.nodes}


def transient(attempts=1):
    return NodeFailure(FailureKind.TRANSIENT, "provider timed out", attempts=attempts)


# ---------------------------------------------------------------- the normal T1 run


def test_t1_runs_to_the_nurse_checkpoint(store):
    setup_graph(store, snap(items_t1()))
    model = FakeModel()
    assert run(store, model) is GraphStatus.WAITING_CONFIRMATION
    assert statuses(store) == {"read_text": S.DONE, "read_vitals": S.DONE, "red_flag": S.DONE,
                               "reasoning": S.DONE, "nurse_check": S.WAITING_CONFIRMATION}
    assert sorted(model.calls) == ["read_text", "reasoning"]  # rules nodes call no model
    (alerts,) = store.outputs_of("g1", "red_flag")
    assert {a.rule_id for a in alerts.alerts if not a.rule_id.startswith(("news2.", "coverage.news2"))} == {
        "vitals.spo2_lt_92", "vitals.rr_ge_24"}
    types = {o.output_type for o in store.outputs_of("g1", "reasoning")}
    assert types == {TypeName.CASE_SUMMARY, TypeName.DEPARTMENT_SUGGESTION}
    assert store.status["g1"] is GraphStatus.WAITING_CONFIRMATION
    assert (EventType.CHECKPOINT_WAITING, "g1", "nurse_check") in store.events
    assert store.run("g1", "read_text").gateway_call_ids == ["call-1"]


def test_missing_intake_abstains_by_rule_without_a_model_call(store):
    setup_graph(store, snap([i for i in items_t1() if i.item_id != "it-intake"]))
    model = FakeModel()
    assert run(store, model) is GraphStatus.WAITING_CONFIRMATION
    assert model.calls == []
    (out,) = store.outputs_of("g1", "reasoning")
    assert isinstance(out, Abstention) and out.missing_data == ["intake history (ClinicalText)"]
    assert store.run("g1", "reasoning").status is S.DONE


# ---------------------------------------------------------------- concurrency, deadline, retries


def t2_with_two_external_cxr(store):
    items = [*items_t1(), cxr("it-cxr-a"), cxr("it-cxr-b")]
    setup_graph(store, snap(items, ex.T2_TIME), Stage.T2, profile_with(reader_cxr=EXT_VISION))
    model = FakeModel(delay=0.05)
    registry = t1_registry(model)
    registry.register(NodeKind.READER_CXR, ProviderKind.EXTERNAL_MODEL, ModelHandler(model))
    return model, registry


def test_independent_readers_run_concurrently(store):
    model, registry = t2_with_two_external_cxr(store)
    assert run(store, model, runner=registry) is GraphStatus.WAITING_CONFIRMATION
    assert model.peak["all"] == 3  # read_text and both CXR Readers at once


def test_global_and_per_provider_limits(store):
    model, registry = t2_with_two_external_cxr(store)
    run(store, model, runner=registry, provider_limits={"external_model:external:vision": 1})
    assert model.peak["external:vision"] == 1 and model.peak["all"] == 2

    other = type(store)()
    model, registry = t2_with_two_external_cxr(other)
    run(other, model, runner=registry, max_concurrency=1)
    assert model.peak["all"] == 1


def test_node_deadline(store):
    setup_graph(store, snap(items_t1()))
    model = FakeModel({"reasoning": ["hang"]})
    assert run(store, model, node_deadline_s=0.1) is GraphStatus.WAITING_CONFIRMATION
    reasoning = store.run("g1", "reasoning")
    assert reasoning.status is S.FAILED and reasoning.error.startswith("timeout")


def test_one_retry_for_a_transient_failure(store):
    setup_graph(store, snap(items_t1()))
    model = FakeModel({"read_text": [transient(), "ok"]})
    run(store, model)
    assert model.count("read_text") == 2
    assert store.run("g1", "read_text").status is S.DONE
    assert store.run("g1", "read_text").gateway_call_ids == ["call-1", "call-2"]


def test_retry_budget_is_shared_and_never_exceeded(store):
    setup_graph(store, snap(items_t1()))
    model = FakeModel({"read_text": [transient(), transient(), "ok"]})
    run(store, model)
    assert model.count("read_text") == 2 and store.run("g1", "read_text").status is S.FAILED

    other = type(store)()
    setup_graph(other, snap(items_t1()))
    model = FakeModel({"read_text": [transient(attempts=2), "ok"]})  # the Gateway already used the repair
    run(other, model)
    assert model.count("read_text") == 1 and other.run("g1", "read_text").status is S.FAILED


def test_refusal_is_terminal_and_reasoning_explains_the_gap(store):
    setup_graph(store, snap(items_t1()))
    model = FakeModel({"read_text": [NodeFailure(FailureKind.REFUSED, "local_only data")]})
    assert run(store, model) is GraphStatus.WAITING_CONFIRMATION
    assert model.count("read_text") == 1
    assert store.run("g1", "read_text").error.startswith("refused")
    (out,) = store.outputs_of("g1", "reasoning")
    assert isinstance(out, Abstention) and "read_text" in out.reason
    assert store.run("g1", "reasoning").cache_key is None  # built on partial inputs: never reused


# ---------------------------------------------------------------- cache


def test_cache_hit_reuses_output_ids_and_makes_no_model_calls(store):
    snapshot = snap(items_t1())
    setup_graph(store, snapshot)
    run(store, FakeModel())
    setup_graph(store, snapshot, graph_id="g2")
    model = FakeModel()
    assert run(store, model, graph_id="g2") is GraphStatus.WAITING_CONFIRMATION
    assert model.calls == []
    for nid in ("read_text", "read_vitals", "red_flag", "reasoning"):
        assert store.run("g2", nid).status is S.CACHED
        assert store.run("g2", nid).output_ids == store.run("g1", nid).output_ids
        assert store.run("g2", nid).gateway_call_ids == []

    nocache = FakeModel()
    setup_graph(store, snapshot, graph_id="g3")
    run(store, nocache, graph_id="g3", use_cache=False)
    assert sorted(nocache.calls) == ["read_text", "reasoning"]


def test_regenerate_recomputes_only_the_swapped_node(store):
    snapshot = snap(items_t1())
    profile = profile_with()
    parent = setup_graph(store, snapshot, profile=profile)
    run(store, FakeModel())
    child = compile_regeneration(parent, snapshot, RegenerateRequest(provider_overrides={"reasoning": EXT_TEXT}),
                                 profile, identity("g2"))
    store.add_graph(child, snapshot)
    model = FakeModel()
    run(store, model, graph_id="g2")
    assert model.calls == ["reasoning"]
    assert statuses(store, "g2")["read_text"] is S.CACHED
    assert store.run("g2", "reasoning").status is S.DONE


def test_cache_is_scoped_to_the_encounter(store):
    setup_graph(store, snap(items_t1()))
    run(store, FakeModel())
    key = store.run("g1", "read_text").cache_key

    async def lookup(encounter_id):
        return await store.lookup_cache(CacheScope(ex.PATIENT, encounter_id), key)

    assert asyncio.run(lookup(ex.ENCOUNTER)).run.node_id == "read_text"
    assert asyncio.run(lookup("e-other")) is None


# ---------------------------------------------------------------- safety


def test_red_flag_failure_fails_the_graph_visibly(store):
    setup_graph(store, snap(items_t1()))
    model = FakeModel()
    registry = t1_registry(model)

    async def broken(node, ctx, inputs, budget=None):
        raise RuntimeError("rule engine crashed")

    registry.register(NodeKind.RED_FLAG, ProviderKind.RULES, broken)
    assert run(store, model, runner=registry) is GraphStatus.FAILED
    st = statuses(store)
    assert st["red_flag"] is S.FAILED and st["reasoning"] is S.SKIPPED and st["nurse_check"] is S.SKIPPED
    assert "reasoning" not in model.calls
    assert not any(e[0] is EventType.CHECKPOINT_WAITING for e in store.events)
    assert store.status["g1"] is GraphStatus.FAILED


def test_reasoning_failure_still_opens_the_checkpoint_on_alerts(store):
    setup_graph(store, snap(items_t1()))
    model = FakeModel({"reasoning": [NodeFailure(FailureKind.REFUSED, "refused")]})
    assert run(store, model) is GraphStatus.WAITING_CONFIRMATION
    assert store.run("g1", "reasoning").status is S.FAILED
    assert store.run("g1", "nurse_check").status is S.WAITING_CONFIRMATION
    assert isinstance(store.outputs_of("g1", "red_flag")[0], Alerts)


def test_model_authored_abstention_is_stored_as_the_output(store):
    setup_graph(store, snap(items_t1()))  # data complete: the soft abstention is the model's (R24 B3)
    model = FakeModel({"reasoning": ["abstain"]})
    assert run(store, model) is GraphStatus.WAITING_CONFIRMATION
    reasoning = store.run("g1", "reasoning")
    assert reasoning.status is S.DONE and reasoning.gateway_call_ids
    (out,) = store.outputs_of("g1", "reasoning")
    assert isinstance(out, Abstention) and out.reason == "unclear"
    assert store.run("g1", "nurse_check").status is S.WAITING_CONFIRMATION


def test_outputs_that_misstate_what_was_read_are_rejected(store):
    setup_graph(store, snap(items_t1()))
    model = FakeModel()
    registry = t1_registry(model)

    async def lying_reader(node, ctx, inputs, budget=None):
        res = await ModelHandler(model)(node, ctx, inputs, budget)
        out = res.outputs[0].model_copy(update={"read_types": [TypeName.VITALS]})
        return NodeResult(outputs=[out], call_ids=res.call_ids)

    registry.register(NodeKind.READER_TEXT, ProviderKind.OWN_MODEL, lying_reader)
    run(store, model, runner=registry)
    assert store.run("g1", "read_text").status is S.FAILED
    assert "read_types" in store.run("g1", "read_text").error


def test_unsupported_node_fails_alone(store):
    _, snapshot = ex.demo_t2_graph()  # t1_registry has no image Reader handler
    setup_graph(store, snapshot, Stage.T2)
    model = FakeModel()
    assert run(store, model) is GraphStatus.WAITING_CONFIRMATION
    assert store.run("g1", "read_cxr_it-cxr").error.startswith("unsupported")
    assert store.run("g1", "reasoning").status is S.DONE  # labs still satisfy the care requirements
    (read,) = [o for o in store.outputs_of("g1", "read_labs") if isinstance(o, Findings)]
    assert read.read_types == [TypeName.LAB_SERIES]


# ---------------------------------------------------------------- recovery and leases


def test_resume_after_a_crash_does_not_rerun_completed_nodes(store):
    setup_graph(store, snap(items_t1()))
    gate = asyncio.Event()  # never set: the first worker dies while Reasoning is running

    async def first_worker():
        model = FakeModel({"reasoning": [gate]})
        task = asyncio.create_task(execute("g1", store, t1_registry(model)))
        while "reasoning" not in model.started:
            await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(first_worker())
    before = statuses(store)
    assert before["reasoning"] is S.RUNNING and before["read_text"] is S.DONE
    done_ids = store.run("g1", "read_text").output_ids
    store.expire_lease("g1")

    model = FakeModel()
    assert run(store, model) is GraphStatus.WAITING_CONFIRMATION
    assert model.calls == ["reasoning"]
    assert store.run("g1", "read_text").output_ids == done_ids


def test_a_second_worker_does_not_run_a_claimed_graph(store):
    setup_graph(store, snap(items_t1()))

    async def go():
        claim = await store.claim("g1", "other-worker")
        assert claim is not None
        return await execute("g1", store, t1_registry(FakeModel()))

    assert asyncio.run(go()) is None
    assert statuses(store)["read_text"] is S.PENDING


def test_a_worker_that_lost_its_lease_stops_writing(store):
    setup_graph(store, snap(items_t1()))
    model = FakeModel()
    registry = t1_registry(model)

    async def steal_lease(node, ctx, inputs, budget=None):
        store.expire_lease("g1")
        await store.claim("g1", "new-worker")
        return await ModelHandler(model)(node, ctx, inputs, budget)

    registry.register(NodeKind.READER_TEXT, ProviderKind.OWN_MODEL, steal_lease)
    assert run(store, model, runner=registry) is None
    assert store.run("g1", "read_text").status is S.RUNNING  # its finish was refused
    assert store.leases["g1"].owner == "new-worker"
