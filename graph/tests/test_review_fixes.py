"""Fixes from the Codex review of 18 Nov 2026: leases, Red-flag wiring, checkpoint opening, cache
identity, call budget, transitive partial inputs, Regenerate, id lengths and atomic graph failure.
Synthetic data, in-memory store, fake model; no network, no DB."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

import pytest
from conftest import (
    EXT_TEXT,
    EXT_VISION,
    FakeModel,
    cxr,
    identity,
    items_t1,
    profile_with,
    setup_graph,
    snap,
    vitals,
)
from medx_contracts import examples as ex
from medx_contracts.api import EventType, RegenerateRequest
from medx_contracts.common import TypeName
from medx_contracts.graph import CaseGraph, Edge, GraphStatus, NodeStatus, ProviderRef
from medx_contracts.nodes import NodeKind, ProviderKind, ReasoningTask
from medx_contracts.outputs import Abstention, AlertSeverity
from medx_contracts.snapshot import build_snapshot

from medx_graph import (
    CompileError,
    ExecutorConfig,
    FailureKind,
    InMemoryRunStore,
    LeaseLost,
    NodeFailure,
    Stage,
    compile_graph,
    compile_regeneration,
    demo_profile,
    execute,
    model_failure,
    profile_from_providers,
    t1_registry,
)
from medx_graph.compiler import MAX_NODE_ID, MAX_OUTPUT_ID, image_reader_id, slot
from medx_graph.nodes import ModelHandler, red_flag
from medx_graph.nodes import vitals as vitals_reader

S = NodeStatus


def run(store, model, graph_id="g1", runner=None, **config):
    return asyncio.run(execute(graph_id, store, runner or t1_registry(model), config=ExecutorConfig(**config)))


async def wait_for(predicate, timeout=2.0):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.005)


def no_vitals():
    return [i for i in items_t1() if i.item_id != "it-vitals"]


# ---------------------------------------------------------------- 1. lease renewal


def test_a_run_longer_than_one_lease_keeps_renewing():
    store = InMemoryRunStore(lease_s=0.15)
    setup_graph(store, snap(items_t1()))
    model = FakeModel(delay=0.12)  # read_text then reasoning: ~0.24 s, longer than one lease
    assert run(store, model) is GraphStatus.WAITING_CONFIRMATION
    assert store.renewals >= 2
    assert "g1" not in store.leases  # released at the end


def test_a_failed_renewal_cancels_the_run_cleanly():
    store = InMemoryRunStore(lease_s=0.15)
    setup_graph(store, snap(items_t1()))
    model = FakeModel({"reasoning": ["hang"]})

    async def go():
        task = asyncio.create_task(execute("g1", store, t1_registry(model)))
        await wait_for(lambda: "reasoning" in model.started)
        store.expire_lease("g1")
        assert await store.claim("g1", "new-worker") is not None
        async with asyncio.timeout(2):  # far less than the 120 s node deadline
            return await task

    assert asyncio.run(go()) is None
    assert store.run("g1", "reasoning").status is S.RUNNING  # nothing written after the loss
    assert store.leases["g1"].owner == "new-worker"  # the old worker's release was fenced


def test_release_and_writes_are_fenced_by_token_and_expiry():
    now = [0.0]
    store = InMemoryRunStore(lease_s=10, clock=lambda: now[0])
    setup_graph(store, snap(items_t1()))

    async def go():
        old = await store.claim("g1", "a")
        now[0] = 11  # expired, not yet taken over
        with pytest.raises(LeaseLost):
            await store.renew(old)
        with pytest.raises(LeaseLost):
            await store.set_graph_status(old, GraphStatus.RUNNING)
        new = await store.claim("g1", "b")
        await store.release(old)  # stale token: no effect
        assert store.leases["g1"] == new
        assert (await store.renew(new)) == new

    asyncio.run(go())


# ---------------------------------------------------------------- 2. Red-flag never waits on a model


def test_red_flag_alerts_do_not_wait_for_a_stalled_text_reader(store):
    items = [i for i in items_t1() if i.item_id != "it-vitals"] + [vitals("it-v-low", spo2=80)]
    setup_graph(store, snap(items))
    gate = asyncio.Event()
    model = FakeModel({"read_text": [gate]})

    async def go():
        task = asyncio.create_task(execute("g1", store, t1_registry(model)))
        await wait_for(lambda: store.run("g1", "red_flag").status is S.DONE)
        assert store.run("g1", "read_text").status is S.RUNNING  # still stalled
        gate.set()
        return await task

    assert asyncio.run(go()) is GraphStatus.WAITING_CONFIRMATION
    (alerts,) = store.outputs_of("g1", "red_flag")
    assert [(a.rule_id, a.severity) for a in alerts.alerts if a.severity is not AlertSeverity.INFO
            and not a.rule_id.startswith("news2.")] == [("vitals.spo2_lt_90", AlertSeverity.CRITICAL)]


def test_intake_only_with_a_reader_timeout_still_opens_the_checkpoint(store):
    setup_graph(store, snap(no_vitals()))
    model = FakeModel({"read_text": ["hang"]})
    assert run(store, model, node_deadline_s=0.2) is GraphStatus.WAITING_CONFIRMATION
    assert store.run("g1", "read_text").error.startswith("timeout")
    (alerts,) = store.outputs_of("g1", "red_flag")
    assert [a.rule_id for a in alerts.alerts] == ["coverage.no_vitals"]
    assert store.run("g1", "red_flag").finished_at < store.run("g1", "read_text").finished_at
    (out,) = store.outputs_of("g1", "reasoning")
    assert isinstance(out, Abstention)
    assert store.run("g1", "nurse_check").status is S.WAITING_CONFIRMATION


def test_weight_only_vitals_give_a_coverage_alert_and_no_all_in_range_claim(store):
    weight = vitals("it-weight", weight_kg=70)
    ctx_node = compile_graph(snap([weight]), Stage.T1, demo_profile(), identity()).node("red_flag")
    from medx_contracts.model_io import RunContext
    ctx = RunContext(graph_id="g1", node_id="red_flag", kind=NodeKind.RED_FLAG, produced_at=ex.T1_TIME,
                     id_prefix="o-g1-red_flag")
    (alerts,) = asyncio.run(red_flag.run_red_flag(ctx_node, ctx, [weight])).outputs
    assert [a.rule_id for a in alerts.alerts] == [
        "coverage.no_measured_vitals", "coverage.news2_not_scored", "coverage.no_intake_text"]
    assert "no measured vital was evaluated" in alerts.alerts[0].message

    reader = demo_profile().provider(NodeKind.READER_VITALS_LABS)
    node = ctx_node.model_copy(update={"node_id": "read_vitals", "kind": NodeKind.READER_VITALS_LABS,
                                       "provider": reader})
    (findings,) = asyncio.run(vitals_reader.run_vitals_labs(node, ctx, [weight])).outputs
    assert "All" not in findings.summary and "nothing was checked" in findings.summary


# ---------------------------------------------------------------- 3. checkpoint after terminal, stored runs


def test_a_handler_cancelled_on_its_own_is_recorded_as_failed_before_the_checkpoint_opens(store):
    setup_graph(store, snap(items_t1()))
    model = FakeModel()
    registry = t1_registry(model)

    async def cancelled(node, ctx, inputs, budget=None):
        raise asyncio.CancelledError  # e.g. an inner HTTP task was cancelled, not this run

    registry.register(NodeKind.REASONING, ProviderKind.OWN_MODEL, cancelled)
    assert run(store, model, runner=registry) is GraphStatus.WAITING_CONFIRMATION
    reasoning = store.run("g1", "reasoning")
    assert reasoning.status is S.FAILED and reasoning.error == "error: the handler was cancelled"
    finished = max(i for i, e in enumerate(store.events) if e == (EventType.NODE_UPDATED, "g1", "reasoning"))
    opened = store.events.index((EventType.CHECKPOINT_WAITING, "g1", "nurse_check"))
    assert finished < opened


# ---------------------------------------------------------------- 4. cache identity


def test_an_unpinned_model_provider_does_not_compile():
    unpinned = ProviderRef(kind=ProviderKind.OWN_MODEL, name="base-model-dev")
    with pytest.raises(CompileError, match="model_version"):
        compile_graph(snap(items_t1()), Stage.T1, profile_with(reader_text=unpinned), identity())


def test_demo_profile_pins_own_model_version_and_prompt_version():
    for ref in demo_profile().defaults.values():
        if ref.kind is ProviderKind.OWN_MODEL:
            assert ref.model_version and ref.params.get("prompt_version")


@dataclass
class FakeInfo:
    """Shaped like medx_gateway.registry.ProviderInfo."""

    name: str
    kind: ProviderKind
    revision: str
    tasks: list[str]
    params: dict = field(default_factory=dict)

    def supports(self, kind, task=None):
        return (f"{kind.value}:{task.value}" if task else kind.value) in self.tasks

    def ref(self, params=None):
        return ProviderRef(kind=self.kind, name=self.name, model_version=self.revision,
                           params={**self.params, **(params or {})})


def test_profile_from_gateway_provider_info():
    qwen = FakeInfo("qwen-9b", ProviderKind.OWN_MODEL, "rev-7", ["reader_text", "reasoning:department"],
                    {"temperature": 0, "prompt_version": "gw-2"})
    ext = FakeInfo("external:gpt", ProviderKind.EXTERNAL_MODEL, "2026-10", ["reasoning:department"],
                   {"prompt_version": "gw-2"})
    profile = profile_from_providers(
        "gw", [qwen, ext],
        {"reader_text": "qwen-9b", "reasoning.department": "qwen-9b"},
        approved={"reasoning.department": ["external:gpt"]},
    )
    ref = profile.provider(NodeKind.READER_TEXT)
    assert (ref.model_version, ref.params) == ("rev-7", {"temperature": 0, "prompt_version": "gw-2"})
    assert profile.approved[slot(NodeKind.REASONING, ReasoningTask.DEPARTMENT)][0].name == "external:gpt"
    assert profile.provider(NodeKind.RED_FLAG).name == red_flag.PROVIDER_NAME  # rules slots from the base
    with pytest.raises(CompileError, match="no Provider"):
        profile_from_providers("gw", [qwen], {"reader_text": "missing"})
    with pytest.raises(CompileError, match="does not serve"):
        profile_from_providers("gw", [ext], {"reader_text": "external:gpt"})


def test_a_graph_without_an_encounter_reads_no_other_visit_and_never_caches(store):
    by_id = {i.item_id: i for i in ex.journey_items()}
    loose = by_id["it-intake"].model_copy(update={"item_id": "it-loose", "encounter_id": None})
    items = [loose, by_id["it-vitals"], by_id["it-t1-confirm"]]  # vitals and decision belong to a visit
    snapshot = build_snapshot(items, ex.PATIENT, ex.T2_TIME, None)
    graph = compile_graph(snapshot, Stage.T2, demo_profile(), identity(at=ex.T2_TIME))
    assert {i for n in graph.nodes for i in n.input_item_ids} == {"it-loose"}

    snapshot = build_snapshot([loose], ex.PATIENT, ex.T1_TIME, None)
    store.add_graph(compile_graph(snapshot, Stage.T1, demo_profile(), identity()), snapshot)
    store.add_graph(compile_graph(snapshot, Stage.T1, demo_profile(), identity("g2")), snapshot)
    lookups = []
    real = store.lookup_cache

    async def counted(scope, key):
        lookups.append(key)
        return await real(scope, key)

    store.lookup_cache = counted
    run(store, FakeModel())
    model = FakeModel()
    run(store, model, graph_id="g2")
    assert lookups == [] and model.calls == ["read_text"]  # no cache: the Reader runs again
    assert all(r.cache_key is None for r in store._history)


# ---------------------------------------------------------------- 5. call budget


def test_after_a_transient_failure_the_retry_gets_one_call_and_no_repair(store):
    setup_graph(store, snap(items_t1()))
    model = FakeModel({"read_text": [NodeFailure(FailureKind.TRANSIENT, "timed out")]})
    run(store, model)
    assert [b for b in model.budgets if b[0] == "read_text"] == [("read_text", 2), ("read_text", 1)]
    assert store.run("g1", "read_text").gateway_call_ids == ["call-1", "call-2"]


@dataclass
class FakeGatewayError(Exception):
    code: str
    transient: bool
    call_ids: list

    def __str__(self):
        return "safe message"


def test_only_transient_gateway_errors_are_retried(store):
    auth = model_failure(FakeGatewayError("provider_error", False, ["c-1"]))  # an HTTP 401
    assert auth.kind is FailureKind.ERROR and auth.call_ids == ["c-1"]
    assert model_failure(FakeGatewayError("timeout", True, ["c-2"])).kind is FailureKind.TRANSIENT
    assert model_failure(FakeGatewayError("policy_refused", False, [])).kind is FailureKind.REFUSED
    invalid = model_failure(FakeGatewayError("invalid_output", False, ["a", "b"]))
    assert (invalid.kind, invalid.attempts) == (FailureKind.INVALID_OUTPUT, 2)

    setup_graph(store, snap(items_t1()))
    model = FakeModel({"read_text": [auth]})
    run(store, model)
    assert model.count("read_text") == 1 and store.run("g1", "read_text").status is S.FAILED


def test_a_timed_out_node_keeps_the_call_id_in_flight(store):
    setup_graph(store, snap(items_t1()))
    model = FakeModel({"reasoning": ["hang"]})
    run(store, model, node_deadline_s=0.1)
    reasoning = store.run("g1", "reasoning")
    assert reasoning.error.startswith("timeout") and reasoning.gateway_call_ids == ["call-2"]


# ---------------------------------------------------------------- 6. partial inputs are transitive


def test_a_result_downstream_of_a_failure_is_never_cacheable(store):
    snapshot = snap(items_t1())
    full = compile_graph(snapshot, Stage.T1, demo_profile(), identity())
    # Same nodes, but read_vitals reaches Reasoning only through Red-flag.
    graph = full.model_copy(update={"edges": [
        e for e in full.edges if not (e.source == "read_vitals" and e.target == "reasoning")]})
    store.add_graph(graph, snapshot)
    model = FakeModel()
    registry = t1_registry(model)

    async def failing(node, ctx, inputs, budget=None):
        return NodeFailure(FailureKind.ERROR, "rule engine down")

    registry.register(NodeKind.READER_VITALS_LABS, ProviderKind.RULES, failing)
    run(store, model, runner=registry)
    assert store.run("g1", "red_flag").status is S.DONE and store.run("g1", "red_flag").cache_key is None
    reasoning = store.run("g1", "reasoning")  # its direct inputs all succeeded
    assert reasoning.status is S.DONE and reasoning.cache_key is None


# ---------------------------------------------------------------- 7. Regenerate resolves overrides server-side


def test_override_resolves_to_the_profiles_ref_and_rejects_other_params():
    snapshot = snap(items_t1())
    profile = profile_with()
    parent = compile_graph(snapshot, Stage.T1, profile, identity("g-parent"))
    bare = ProviderRef(kind=EXT_TEXT.kind, name=EXT_TEXT.name)  # no version, no params
    child = compile_regeneration(parent, snapshot, RegenerateRequest(provider_overrides={"reasoning": bare}),
                                 profile, identity("g-child"))
    assert child.node("reasoning").provider == EXT_TEXT
    hot = EXT_TEXT.model_copy(update={"params": {"prompt_version": "gw-2", "temperature": 1.5}})
    with pytest.raises(CompileError, match="params"):
        compile_regeneration(parent, snapshot, RegenerateRequest(provider_overrides={"reasoning": hot}),
                             profile, identity("g-child"))


def test_a_parent_not_from_a_template_is_rejected():
    snapshot = snap(items_t1())
    profile = profile_with()
    parent = compile_graph(snapshot, Stage.T1, profile, identity("g-parent"))
    odd = parent.model_copy(update={"edges": [*parent.edges, Edge(source="read_text", target="red_flag",
                                                                   type=TypeName.FINDINGS)]})
    with pytest.raises(CompileError, match="supported template"):
        compile_regeneration(odd, snapshot, RegenerateRequest(provider_overrides={"reasoning": EXT_TEXT}),
                             profile, identity("g-child"))


# ---------------------------------------------------------------- 8. id lengths


def test_long_item_and_graph_ids_fit_the_backend_columns(store):
    long_a, long_b = "c" * 127 + "a", "c" * 127 + "b"
    assert len(long_a) == 128
    a, b = image_reader_id("read_cxr", long_a), image_reader_id("read_cxr", long_b)
    assert len(a) <= MAX_NODE_ID and len(b) <= MAX_NODE_ID and a != b

    graph_id = "g" * 128
    items = [*items_t1(), cxr(long_a), cxr(long_b)]
    setup_graph(store, snap(items, ex.T2_TIME), Stage.T2, profile_with(reader_cxr=EXT_VISION), graph_id=graph_id)
    model = FakeModel()
    registry = t1_registry(model)
    registry.register(NodeKind.READER_CXR, ProviderKind.EXTERNAL_MODEL, ModelHandler(model))
    assert run(store, model, graph_id=graph_id, runner=registry) is GraphStatus.WAITING_CONFIRMATION
    graph: CaseGraph = store.graphs[graph_id][0]
    assert all(len(n.node_id) <= MAX_NODE_ID for n in graph.nodes)
    stored = [o for o in store.outputs.values() if o.graph_id == graph_id]
    assert len(stored) >= 6 and all(len(o.output_id) <= MAX_OUTPUT_ID for o in stored)
    assert len({o.output_id for o in stored}) == len(stored)


# ---------------------------------------------------------------- 9. graph failure with the last node event


class RecordingStore(InMemoryRunStore):
    def __init__(self):
        super().__init__()
        self.seen: list[tuple[str, NodeStatus, GraphStatus]] = []
        self.status_writes: list[GraphStatus] = []

    async def finish_node(self, claim, run, outputs, *, graph_status=None):
        await super().finish_node(claim, run, outputs, graph_status=graph_status)
        self.seen.append((run.node_id, run.status, self.status[run.graph_id]))

    async def set_graph_status(self, claim, status):
        await super().set_graph_status(claim, status)
        self.status_writes.append(status)


def test_the_skipped_checkpoint_and_the_failed_graph_are_one_write():
    store = RecordingStore()
    setup_graph(store, snap(items_t1()))
    model = FakeModel()
    registry = t1_registry(model)

    async def broken(node, ctx, inputs, budget=None):
        raise RuntimeError("rule engine crashed")

    registry.register(NodeKind.RED_FLAG, ProviderKind.RULES, broken)
    assert run(store, model, runner=registry) is GraphStatus.FAILED
    assert ("nurse_check", S.SKIPPED, GraphStatus.FAILED) in store.seen
    assert store.status_writes == [GraphStatus.RUNNING]  # no separate FAILED write afterwards
