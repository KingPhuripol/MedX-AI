"""Typed Graph Executor (S1-R66, proposal 3.2.3).

`execute(graph_id, store, runner)` runs one compiled Case Graph until its Human Checkpoint
is waiting for staff (or the graph fails). Per node:

1. wait until every upstream node it depends on has a terminal, stored run;
2. resolve inputs: the node's Snapshot items, then upstream outputs along typed edges;
3. Reasoning only: `rule_abstention()` decides Abstention from missing data (DESIGN.md C2);
4. look up the Output Store by CacheKey; a hit reuses the earlier output ids, no model call;
5. otherwise run the handler under the semaphores, the node deadline and the call budget;
6. check the outputs (types, count, `check_output()`) and store them with the run.

Safety rules:
- Red-flag depends only on deterministic inputs: its raw Vitals items and rules Readers. It never
  waits for or reads a model Reader, so a stalled model cannot delay the Alerts, and with no
  vitals at all it still runs and says so in a coverage Alert;
- a Red-flag failure fails the graph: its downstream nodes are skipped and the checkpoint is
  not opened, so staff handle it outside the normal review path;
- a Reasoning failure does not block the checkpoint: it opens with the Red-flag Alerts and the
  failed run is visible (DESIGN.md C11). The checkpoint opens only after every upstream run is
  stored as done, cached, skipped or failed;
- a model may abstain softly (R24 behaviour 3); its Abstention is stored as the node's output.
  The hard gate is `rule_abstention()` before any call;
- a result built on partial inputs (any upstream node, direct or not, failed or was itself
  partial) is stored without a cache_key, so it is never reused as if the inputs had been complete;
- a graph without an encounter never uses the cache.

The worker holds a lease on the graph and renews it about every third of the lease. If a renewal
fails (LeaseLost), the run is cancelled and nothing more is written. On recovery, nodes that are
done, cached, skipped, failed or waiting keep their state; only pending and interrupted (running)
nodes run again.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime

from medx_contracts.graph import CacheKey, GraphNode, GraphStatus, NodeRun, NodeStatus, input_hash
from medx_contracts.model_io import RunContext, rule_abstention
from medx_contracts.nodes import NodeKind, produces
from medx_contracts.outputs import Abstention, OutputBase, check_output

from .compiler import deterministic_source, output_id_prefix, validate_graph
from .ports import (
    CacheScope,
    CallBudget,
    Claim,
    FailureKind,
    LeaseLost,
    NodeFailure,
    NodeResult,
    NodeRunner,
    RunState,
    RunStore,
)

log = logging.getLogger("medx_graph.executor")

OK = {NodeStatus.DONE, NodeStatus.CACHED}
SETTLED = {NodeStatus.DONE, NodeStatus.CACHED, NodeStatus.SKIPPED, NodeStatus.FAILED, NodeStatus.WAITING_CONFIRMATION}


@dataclass(frozen=True)
class ExecutorConfig:
    max_concurrency: int = 8
    """Nodes running handlers at once, across the graph."""
    provider_limit: int = 2
    """Concurrent calls per Provider (kind + name) unless `provider_limits` says otherwise."""
    provider_limits: dict[str, int] = field(default_factory=dict)
    """Per-Provider overrides, keyed 'kind:name', e.g. {'own_model:base-model-dev': 1}."""
    node_deadline_s: float = 120.0
    """Overall time for one node: semaphore waits, every attempt and the retry included."""
    max_attempts: int = 2
    """Gateway calls per node, the Gateway's repair call included: a first call plus one repair or one
    retry after a transient failure."""
    use_cache: bool = True
    """False reruns every node (reproducibility evaluation); results are still stored."""


def utcnow() -> datetime:
    return datetime.now(UTC)


def _cancelling() -> int:
    task = asyncio.current_task()
    return task.cancelling() if task is not None else 0


class _Lease:
    """The worker's claim, renewed in the background."""

    def __init__(self, store: RunStore, claim: Claim) -> None:
        self.store, self.claim, self.lost = store, claim, False

    async def keep(self, run: asyncio.Task) -> None:
        while True:
            await asyncio.sleep(self.claim.lease_s / 3)
            try:
                self.claim = await self.store.renew(self.claim)
            except LeaseLost:
                log.warning("lease on %s lost on renewal; cancelling the run", self.claim.graph_id)
                self.lost = True
                run.cancel()
                return
            except Exception:  # a store hiccup: try again next tick; writes stay fenced by the token
                log.exception("renewing the lease on %s failed", self.claim.graph_id)


async def execute(
    graph_id: str,
    store: RunStore,
    runner: NodeRunner,
    *,
    config: ExecutorConfig | None = None,
    owner: str = "executor",
    now=utcnow,
) -> GraphStatus | None:
    """Run the graph. Returns its status afterwards, or None if another worker holds it or the lease was lost."""
    claim = await store.claim(graph_id, owner)
    if claim is None:
        return None
    lease = _Lease(store, claim)
    run = asyncio.create_task(_start(graph_id, store, runner, lease, config or ExecutorConfig(), now))
    keeper = asyncio.create_task(lease.keep(run))
    try:
        return await run
    except LeaseLost:
        log.warning("lease on %s lost; stopping without further writes", graph_id)
        return None
    except asyncio.CancelledError:
        if lease.lost and not _cancelling():
            return None  # the keeper cancelled the run, not our caller
        raise
    finally:
        keeper.cancel()
        await asyncio.gather(keeper, return_exceptions=True)
        await store.release(lease.claim)


async def _start(graph_id: str, store: RunStore, runner: NodeRunner, lease: _Lease, config: ExecutorConfig,
                 now) -> GraphStatus:
    state = await store.load(graph_id)
    return await _Run(state, store, runner, lease, config, now).go()


class _Run:
    def __init__(self, state: RunState, store: RunStore, runner: NodeRunner, lease: _Lease,
                 config: ExecutorConfig, now) -> None:
        self.graph, self.snapshot = state.graph, state.snapshot
        self.initial_status = state.status
        self.status: dict[str, NodeStatus] = {nid: r.status for nid, r in state.runs.items()}
        self.store, self.runner, self.lease, self.config, self.now = store, runner, lease, config, now
        self.items = {i.item_id: i for i in self.snapshot.items}
        self.outputs: dict[str, list[OutputBase]] = {}
        self.incoming: dict[str, list] = defaultdict(list)
        for e in self.graph.edges:
            if self._depends_on(self.graph.node(e.target), self.graph.node(e.source)):
                self.incoming[e.target].append(e)
        self.cacheable = self.graph.encounter_id is not None
        self.scope = CacheScope(self.graph.patient_id, self.graph.encounter_id)
        self.global_sem = asyncio.Semaphore(config.max_concurrency)
        self.provider_sems: dict[str, asyncio.Semaphore] = {}
        self.runs = state.runs
        self.partial: set[str] = set()
        """Nodes whose result is missing or was built on missing upstream results, directly or not."""
        self.graph_failed_written = state.status is GraphStatus.FAILED

    @property
    def claim(self) -> Claim:
        return self.lease.claim

    @staticmethod
    def _depends_on(target: GraphNode, source: GraphNode) -> bool:
        """Red-flag never depends on a model: edges from model Readers into it are not waited for or read."""
        return target.kind is not NodeKind.RED_FLAG or deterministic_source(source)

    def _sources(self, nid: str) -> set[str]:
        return {e.source for e in self.incoming[nid]}

    async def go(self) -> GraphStatus:
        if self.initial_status in (GraphStatus.COMPLETED, GraphStatus.FAILED):
            return self.initial_status
        problems = validate_graph(self.graph, self.snapshot)
        if problems:
            log.error("graph %s is invalid; not running it: %s", self.graph.graph_id, problems)
            await self.store.set_graph_status(self.claim, GraphStatus.FAILED)
            return GraphStatus.FAILED
        for nid, run in self.runs.items():
            if run.status in OK:
                self.outputs[nid] = await self.store.load_outputs(run.output_ids)
                if run.cache_key is None and self.cacheable:
                    self.partial.add(nid)  # stored without a key: it was built on partial inputs
            elif run.status is NodeStatus.RUNNING:
                self.status[nid] = NodeStatus.PENDING  # interrupted: run it again
            elif run.status in SETTLED:
                self.partial.add(nid)
        if self.initial_status is GraphStatus.COMPILED:
            await self.store.set_graph_status(self.claim, GraphStatus.RUNNING)

        settled = {nid: asyncio.Event() for nid in self.status}
        for nid, st in self.status.items():
            if st in SETTLED:
                settled[nid].set()

        async def task(nid: str) -> None:
            for source in self._sources(nid):
                await settled[source].wait()
            try:
                await self._process(self.graph.node(nid))
            except asyncio.CancelledError:
                if _cancelling():
                    raise  # the whole run is shutting down
                raise RuntimeError(f"{nid}: cancelled outside its handler") from None
            settled[nid].set()  # only once its terminal run is stored

        try:
            async with asyncio.TaskGroup() as tg:
                for nid, st in self.status.items():
                    if st not in SETTLED:
                        tg.create_task(task(nid))
        except BaseExceptionGroup as eg:
            lost, rest = eg.split(LeaseLost)
            if lost is not None and rest is None:
                raise LeaseLost(str(lost.exceptions[0])) from eg
            raise
        return await self._finish_graph()

    # ------------------------------------------------------------ per node

    async def _process(self, node: GraphNode) -> None:
        if node.kind is NodeKind.HUMAN_CHECKPOINT:
            return await self._checkpoint(node)
        sources = self._sources(node.node_id)
        failed = sorted(s for s in sources if self.status[s] not in OK)
        partial = bool(failed) or bool(sources & self.partial)
        if any(self.graph.node(s).kind is NodeKind.RED_FLAG for s in failed):
            return await self._finish(node, NodeStatus.SKIPPED, error="skipped: Red-flag failed")
        inputs = self._inputs(node)
        if not inputs and node.kind is not NodeKind.RED_FLAG:  # Red-flag runs anyway: its coverage Alert
            return await self._finish(node, NodeStatus.SKIPPED, error=f"skipped: no input (failed: {', '.join(failed)})")
        ctx = RunContext(
            graph_id=self.graph.graph_id, node_id=node.node_id, kind=node.kind, task=node.task,
            produced_at=self.now(), id_prefix=output_id_prefix(self.graph.graph_id, node.node_id),
        )
        cache_key = None
        if self.cacheable and not partial:  # never reuse a result built on partial inputs
            cache_key = CacheKey.for_node(node, input_hash(inputs)).digest()

        abstention = rule_abstention(ctx, inputs)
        if abstention is not None:
            if failed:
                abstention = abstention.model_copy(
                    update={"reason": f"Required data is missing. These upstream nodes failed: {', '.join(failed)}."}
                )
            return await self._finish(node, NodeStatus.DONE, outputs=[abstention], cache_key=cache_key,
                                      partial=partial)

        if self.config.use_cache and cache_key is not None:
            hit = await self.store.lookup_cache(self.scope, cache_key)
            if hit is not None and not self._problems(node, ctx, inputs, hit.outputs, fresh=False):
                return await self._finish(node, NodeStatus.CACHED, outputs=hit.outputs, cache_key=cache_key,
                                          new_outputs=False)

        started = self.now()
        await self.store.start_node(self.claim, NodeRun(
            graph_id=self.graph.graph_id, node_id=node.node_id, status=NodeStatus.RUNNING,
            cache_key=cache_key, started_at=started,
        ))
        result = await self._call(node, ctx, inputs)
        if isinstance(result, NodeResult):
            problems = self._problems(node, ctx, inputs, result.outputs, fresh=True)
            if problems:
                log.warning("%s: invalid outputs: %s", node.node_id, problems)
                result = NodeFailure(FailureKind.INVALID_OUTPUT, "; ".join(problems), call_ids=result.call_ids)
        if isinstance(result, NodeFailure):
            return await self._finish(node, NodeStatus.FAILED, cache_key=cache_key, started_at=started,
                                      error=f"{result.kind}: {result.message}", call_ids=result.call_ids)
        await self._finish(node, NodeStatus.DONE, outputs=result.outputs, cache_key=cache_key, started_at=started,
                           call_ids=result.call_ids, partial=partial)

    def _inputs(self, node: GraphNode) -> list:
        """Snapshot items in the node's order, then upstream outputs in edge order (edges are sorted)."""
        inputs: list = [self.items[i] for i in node.input_item_ids]
        seen: set[str] = set()
        for e in self.incoming[node.node_id]:
            for o in self.outputs.get(e.source, []):
                if o.output_type == e.type and o.output_id not in seen:
                    seen.add(o.output_id)
                    inputs.append(o)
        return inputs

    async def _call(self, node: GraphNode, ctx: RunContext, inputs: list) -> NodeResult | NodeFailure:
        """Run the handler within the call budget, inside the node's overall deadline.

        The budget counts Gateway calls: after a transient first failure that used one call, the
        retry gets `max_calls=1` (no repair). Only a TRANSIENT failure is retried. The call-id sink
        keeps the ids of a call that is in flight when the deadline passes.
        """
        sink: list[str] = []
        ids: list[str] = []
        used = 0

        def collect(more: list[str]) -> list[str]:
            ids[:] = list(dict.fromkeys([*ids, *sink, *more]))
            return list(ids)

        try:
            async with asyncio.timeout(self.config.node_deadline_s):
                while True:
                    before = len(sink)
                    budget = CallBudget(max_calls=self.config.max_attempts - used, call_ids=sink)
                    async with self._provider_sem(node), self.global_sem:
                        res = await self.runner.run(node, ctx, list(inputs), budget)
                    if isinstance(res, NodeResult):
                        return NodeResult(outputs=res.outputs, call_ids=collect(res.call_ids))
                    collect(res.call_ids)
                    used += max(res.attempts, len(sink) - before, 1)
                    if res.kind is FailureKind.TRANSIENT and used < self.config.max_attempts:
                        log.info("%s: transient failure, retrying once with %d call(s) left", node.node_id,
                                 self.config.max_attempts - used)
                        continue
                    return replace(res, call_ids=list(ids))
        except TimeoutError:
            return NodeFailure(FailureKind.TIMEOUT, f"node deadline of {self.config.node_deadline_s}s passed",
                               call_ids=collect([]))
        except asyncio.CancelledError:
            if _cancelling():
                raise  # the run is shutting down (lease lost, worker stopping): recovery reruns the node
            log.warning("%s: the handler was cancelled", node.node_id)
            return NodeFailure(FailureKind.ERROR, "the handler was cancelled", call_ids=collect([]))
        except Exception as e:  # a handler bug must not take down the other nodes
            log.exception("%s: handler raised", node.node_id)
            return NodeFailure(FailureKind.ERROR, f"handler raised {type(e).__name__}", call_ids=collect([]))

    def _provider_sem(self, node: GraphNode) -> asyncio.Semaphore:
        key = f"{node.provider.kind}:{node.provider.name}"
        if key not in self.provider_sems:
            self.provider_sems[key] = asyncio.Semaphore(self.config.provider_limits.get(key, self.config.provider_limit))
        return self.provider_sems[key]

    def _problems(self, node: GraphNode, ctx: RunContext, inputs: list, outputs: list[OutputBase],
                  fresh: bool) -> list[str]:
        """Why these outputs cannot be stored for this node (empty list = OK).

        `fresh` outputs were just made, so they must carry this run's ids; cached outputs keep
        the ids, graph and time of the run that first made them.
        """
        if not outputs:
            return ["the node produced no outputs"]
        problems: list[str] = []
        allowed = produces(node.kind, node.provider.kind, node.task, params=node.provider.params)
        types = [o.output_type for o in outputs]
        for o in outputs:
            if o.output_type not in allowed:
                problems.append(f"{o.output_id}: {node.kind} does not produce {o.output_type}")
            if fresh and (o.graph_id != ctx.graph_id or o.node_id != ctx.node_id
                          or not o.output_id.startswith(ctx.id_prefix + "-")):
                problems.append(f"{o.output_id}: ids must come from the run context")
            problems += check_output(o, inputs)
        if len({o.output_id for o in outputs}) != len(outputs):
            problems.append("duplicate output ids")
        if node.kind is NodeKind.REASONING:
            if any(isinstance(o, Abstention) for o in outputs):
                if len(outputs) != 1:  # a soft model abstention (R24 behaviour 3) stands alone
                    problems.append(f"an Abstention must be Reasoning's only output, got {types}")
            elif sorted(types) != sorted(set(types)) or len(types) != 2:
                problems.append(f"Reasoning must produce one CaseSummary and one main result, got {types}")
        elif len(outputs) != 1:
            problems.append(f"{node.kind} must produce exactly one output, got {len(outputs)}")
        return problems

    async def _finish(self, node: GraphNode, status: NodeStatus, *, outputs: list[OutputBase] = (),
                      cache_key: str | None = None, started_at: datetime | None = None, error: str | None = None,
                      call_ids: list[str] = (), new_outputs: bool = True, partial: bool = False,
                      graph_status: GraphStatus | None = None) -> None:
        outputs = list(outputs)
        run = NodeRun(
            graph_id=self.graph.graph_id, node_id=node.node_id, status=status, cache_key=cache_key,
            output_ids=[o.output_id for o in outputs], gateway_call_ids=list(call_ids),
            started_at=started_at or self.now(), finished_at=self.now(), error=error,
        )
        await self.store.finish_node(self.claim, run, outputs if new_outputs else [], graph_status=graph_status)
        self.status[node.node_id] = status
        if graph_status is GraphStatus.FAILED:
            self.graph_failed_written = True
        if status in OK:
            self.outputs[node.node_id] = outputs
        if partial or status not in OK:
            self.partial.add(node.node_id)

    # ------------------------------------------------------------ checkpoint and graph status

    def _red_flag_failed(self) -> bool:
        return any(self.status[n.node_id] not in OK for n in self.graph.nodes if n.kind is NodeKind.RED_FLAG)

    async def _checkpoint(self, node: GraphNode) -> None:
        unsettled = sorted(s for s in self._sources(node.node_id) if self.status[s] not in SETTLED)
        if unsettled:  # cannot happen through task(); refuse rather than open on a running node
            raise RuntimeError(f"{node.node_id}: upstream runs are not finished: {unsettled}")
        if self._red_flag_failed():
            return await self._finish(node, NodeStatus.SKIPPED, graph_status=GraphStatus.FAILED,
                                      error="not opened: Red-flag failed; the graph needs manual handling")
        if not self._inputs(node):
            return await self._finish(node, NodeStatus.SKIPPED, graph_status=GraphStatus.FAILED,
                                      error="not opened: nothing reached the checkpoint")
        at = self.now()
        run = NodeRun(graph_id=self.graph.graph_id, node_id=node.node_id,
                      status=NodeStatus.WAITING_CONFIRMATION, started_at=at)
        await self.store.open_checkpoint(self.claim, run)
        self.status[node.node_id] = NodeStatus.WAITING_CONFIRMATION

    async def _finish_graph(self) -> GraphStatus:
        cp = next(n.node_id for n in self.graph.nodes if n.kind is NodeKind.HUMAN_CHECKPOINT)
        if self._red_flag_failed() or self.status[cp] in (NodeStatus.SKIPPED, NodeStatus.FAILED):
            if not self.graph_failed_written:
                await self.store.set_graph_status(self.claim, GraphStatus.FAILED)
            return GraphStatus.FAILED
        if self.status[cp] is NodeStatus.WAITING_CONFIRMATION:
            return GraphStatus.WAITING_CONFIRMATION  # open_checkpoint already set it
        return self.initial_status
