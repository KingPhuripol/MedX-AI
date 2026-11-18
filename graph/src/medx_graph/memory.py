"""An in-memory RunStore for tests and local runs. Not for production: nothing survives the process.

Each method finishes without awaiting anything, so on one event loop it is atomic, like the
backend's one-transaction-per-method rule. Leases expire after `lease_s` on `clock` unless renewed,
and every write checks the lease's token and expiry first (what a Postgres store does in the same
transaction as the write).
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable

from medx_contracts.api import EventType
from medx_contracts.graph import CaseGraph, GraphStatus, NodeRun, NodeStatus
from medx_contracts.outputs import OutputBase
from medx_contracts.snapshot import Snapshot

from .ports import CachedRun, CacheScope, Claim, LeaseLost, RunState

REUSABLE = {NodeStatus.DONE, NodeStatus.CACHED}


class InMemoryRunStore:
    def __init__(self, *, lease_s: float = 30.0, clock: Callable[[], float] = time.monotonic) -> None:
        self.lease_s = lease_s
        self.clock = clock
        self.graphs: dict[str, tuple[CaseGraph, Snapshot]] = {}
        self.status: dict[str, GraphStatus] = {}
        self.runs: dict[tuple[str, str], NodeRun] = {}
        self.outputs: dict[str, OutputBase] = {}
        self.events: list[tuple[EventType, str, str | None]] = []
        """(type, graph_id, node_id), in the order published."""
        self.leases: dict[str, Claim] = {}
        self.expires: dict[str, float] = {}
        """graph_id -> clock time the lease runs out."""
        self.renewals = 0
        self._history: list[NodeRun] = []
        """Every finished run, oldest first: the cache index."""

    # ------------------------------------------------------------ not part of RunStore

    def add_graph(self, graph: CaseGraph, snapshot: Snapshot) -> None:
        """What the backend does after compiling: save the graph and Snapshot, one pending run per node,
        and publish graph_compiled."""
        if graph.graph_id in self.graphs:
            raise ValueError(f"graph {graph.graph_id} already exists (append-only)")
        self.graphs[graph.graph_id] = (graph, snapshot)
        self.status[graph.graph_id] = GraphStatus.COMPILED
        for n in graph.nodes:
            self.runs[(graph.graph_id, n.node_id)] = NodeRun(
                graph_id=graph.graph_id, node_id=n.node_id, status=NodeStatus.PENDING
            )
        self.events.append((EventType.GRAPH_COMPILED, graph.graph_id, None))

    def expire_lease(self, graph_id: str) -> None:
        """Simulate a dead worker's lease running out."""
        self.leases.pop(graph_id, None)
        self.expires.pop(graph_id, None)

    def run(self, graph_id: str, node_id: str) -> NodeRun:
        return self.runs[(graph_id, node_id)]

    def outputs_of(self, graph_id: str, node_id: str) -> list[OutputBase]:
        return [self.outputs[i] for i in self.run(graph_id, node_id).output_ids]

    # ------------------------------------------------------------ RunStore

    async def claim(self, graph_id: str, owner: str) -> Claim | None:
        if graph_id not in self.graphs:
            raise KeyError(graph_id)
        if self._live(graph_id):
            return None
        claim = Claim(graph_id=graph_id, owner=owner, token=uuid.uuid4().hex, lease_s=self.lease_s)
        self.leases[graph_id] = claim
        self.expires[graph_id] = self.clock() + claim.lease_s
        return claim

    async def renew(self, claim: Claim) -> Claim:
        self._check(claim)
        self.expires[claim.graph_id] = self.clock() + claim.lease_s
        self.renewals += 1
        return claim

    async def release(self, claim: Claim) -> None:
        held = self.leases.get(claim.graph_id)
        if held is not None and held.token == claim.token:
            del self.leases[claim.graph_id]
            self.expires.pop(claim.graph_id, None)

    async def load(self, graph_id: str) -> RunState:
        graph, snapshot = self.graphs[graph_id]
        runs = {n.node_id: self.runs[(graph_id, n.node_id)] for n in graph.nodes}
        return RunState(graph=graph, snapshot=snapshot, status=self.status[graph_id], runs=runs)

    async def load_outputs(self, output_ids: list[str]) -> list[OutputBase]:
        return [self.outputs[i] for i in output_ids]

    async def lookup_cache(self, scope: CacheScope, cache_key: str) -> CachedRun | None:
        if scope.encounter_id is None:
            return None  # no encounter, no cache (the Executor does not ask either)
        for run in reversed(self._history):
            graph, _ = self.graphs[run.graph_id]
            if (graph.patient_id, graph.encounter_id) != (scope.patient_id, scope.encounter_id):
                continue
            if run.cache_key != cache_key or run.status not in REUSABLE:
                continue
            if all(i in self.outputs for i in run.output_ids):
                return CachedRun(run=run, outputs=[self.outputs[i] for i in run.output_ids])
        return None

    async def set_graph_status(self, claim: Claim, status: GraphStatus) -> None:
        self._check(claim)
        self.status[claim.graph_id] = status

    async def start_node(self, claim: Claim, run: NodeRun) -> None:
        self._check(claim)
        self.runs[(run.graph_id, run.node_id)] = run
        self.events.append((EventType.NODE_UPDATED, run.graph_id, run.node_id))

    async def finish_node(self, claim: Claim, run: NodeRun, outputs: list[OutputBase], *,
                          graph_status: GraphStatus | None = None) -> None:
        self._check(claim)
        for o in outputs:
            if o.output_id in self.outputs:
                raise ValueError(f"output {o.output_id} already stored (append-only)")
        for o in outputs:
            self.outputs[o.output_id] = o
        self.runs[(run.graph_id, run.node_id)] = run
        if graph_status is not None:
            self.status[run.graph_id] = graph_status
        self._history.append(run)
        self.events.append((EventType.NODE_UPDATED, run.graph_id, run.node_id))

    async def open_checkpoint(self, claim: Claim, run: NodeRun) -> None:
        self._check(claim)
        self.runs[(run.graph_id, run.node_id)] = run
        self.status[run.graph_id] = GraphStatus.WAITING_CONFIRMATION
        self.events.append((EventType.NODE_UPDATED, run.graph_id, run.node_id))
        self.events.append((EventType.CHECKPOINT_WAITING, run.graph_id, run.node_id))

    def _live(self, graph_id: str) -> bool:
        return graph_id in self.leases and self.clock() < self.expires[graph_id]

    def _check(self, claim: Claim) -> None:
        held = self.leases.get(claim.graph_id)
        if held is None or held.token != claim.token or not self._live(claim.graph_id):
            raise LeaseLost(f"lease on {claim.graph_id} is no longer held by {claim.owner}")
