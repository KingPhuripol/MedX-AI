"""`PostgresRunStore`: medx_graph.ports.RunStore on the backend's tables.

Every method is one transaction in its own session (the Executor calls them from concurrent tasks).
The lease row in `graph_leases` fences every write. Each mutating method:
1. checks that the run (and every new output) belongs to the claimed graph;
2. locks the lease row first (`SELECT ... FOR UPDATE`) and checks the token;
3. takes its other locks and makes its writes;
4. right before commit, checks `expires_at > clock_timestamp()` again in the same transaction.
It raises `LeaseLost` (and writes nothing) if the token or the expiry check fails. Expiry uses the
database clock, so workers on different machines agree on it, and the final check means a lease
that ran out while the transaction waited for a lock can't commit a write.

Lock order matches `checkpoints.decide()`: a node's run row before the graph row. Events go through
`events.record`, last in each transaction, so they reach the streams in commit order.

Experiment graphs (Regenerate / Ablation) publish no events (docs/api/events.md), and their runs are
never a cache hit: a cached output is reused as is, so an experiment's output must not reach a live
graph through the cache. (The RunStore can't tell which graph is asking, so experiments don't reuse
each other's outputs either; they still reuse live ones.)
"""

from __future__ import annotations

import uuid

from medx_contracts import NodeStatus, Snapshot
from medx_contracts.graph import GraphStatus, NodeRun
from medx_contracts.outputs import OutputBase
from medx_graph import CachedRun, CacheScope, Claim, LeaseLost, RunState
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .. import events, models, store, workflow_state
from ..checkpoints import pharmacy_review_is_stale
from .jobs import is_current_attempt

REUSABLE = (NodeStatus.DONE, NodeStatus.CACHED)
CACHE_CANDIDATES = 20
"""Newest runs with a matching CacheKey to try before giving up (one whose outputs are all present wins)."""


class PostgresRunStore:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], *, lease_s: float = 30.0) -> None:
        self.sessionmaker = sessionmaker
        self.lease_s = lease_s
        self._graphs: dict[str, tuple[str, bool]] = {}
        """graph_id -> (patient_id, experiment). Both never change."""

    # ------------------------------------------------------------ lease

    async def claim(self, graph_id: str, owner: str) -> Claim | None:
        token = uuid.uuid4().hex
        async with self.sessionmaker() as s, s.begin():
            if await s.scalar(select(models.Graph.graph_id).where(models.Graph.graph_id == graph_id)) is None:
                raise KeyError(graph_id)
            got = await s.scalar(
                text(
                    "INSERT INTO graph_leases (graph_id, owner, token, expires_at) "
                    "VALUES (:g, :o, :t, clock_timestamp() + make_interval(secs => :s)) "
                    "ON CONFLICT (graph_id) DO UPDATE SET owner = EXCLUDED.owner, token = EXCLUDED.token, "
                    "expires_at = EXCLUDED.expires_at WHERE graph_leases.expires_at <= clock_timestamp() "
                    "RETURNING token"
                ),
                {"g": graph_id, "o": owner[:128], "t": token, "s": self.lease_s},
            )
        if got != token:
            return None  # a live lease is held by another worker
        return Claim(graph_id=graph_id, owner=owner, token=token, lease_s=self.lease_s)

    async def renew(self, claim: Claim) -> Claim:
        async with self.sessionmaker() as s, s.begin():
            got = await s.scalar(
                text(
                    "UPDATE graph_leases SET expires_at = clock_timestamp() + make_interval(secs => :s) "
                    "WHERE graph_id = :g AND token = :t AND expires_at > clock_timestamp() RETURNING token"
                ),
                {"g": claim.graph_id, "t": claim.token, "s": claim.lease_s},
            )
        if got is None:
            raise LeaseLost(f"lease on {claim.graph_id} is no longer held by {claim.owner}")
        return claim

    async def release(self, claim: Claim) -> None:
        async with self.sessionmaker() as s, s.begin():
            await s.execute(text("DELETE FROM graph_leases WHERE graph_id = :g AND token = :t"),
                            {"g": claim.graph_id, "t": claim.token})

    @staticmethod
    def _same_graph(claim: Claim, run: NodeRun, outputs: list[OutputBase] = ()) -> None:
        if run.graph_id != claim.graph_id or any(o.graph_id != claim.graph_id for o in outputs):
            raise ValueError(f"a write for graph {run.graph_id} under the lease of {claim.graph_id}")

    @staticmethod
    async def _fence(s: AsyncSession, claim: Claim) -> None:
        """Lock the lease row (before any other lock) and check the token and expiry."""
        row = (
            await s.execute(
                text("SELECT token, expires_at > clock_timestamp() AS live FROM graph_leases "
                     "WHERE graph_id = :g FOR UPDATE"),
                {"g": claim.graph_id},
            )
        ).first()
        if row is None or row.token != claim.token or not row.live:
            raise LeaseLost(f"lease on {claim.graph_id} is no longer held by {claim.owner}")

    @staticmethod
    async def _still_live(s: AsyncSession, claim: Claim) -> None:
        """The last statement before commit: the lease (still locked by us) has not run out meanwhile."""
        await s.flush()
        live = await s.scalar(
            text("SELECT expires_at > clock_timestamp() FROM graph_leases WHERE graph_id = :g AND token = :t"),
            {"g": claim.graph_id, "t": claim.token},
        )
        if not live:
            raise LeaseLost(f"lease on {claim.graph_id} ran out before the write committed")

    # ------------------------------------------------------------ reading

    async def load(self, graph_id: str) -> RunState:
        async with self.sessionmaker() as s:
            row = await s.get(models.Graph, graph_id)
            if row is None:
                raise KeyError(graph_id)
            runs = (await s.scalars(select(models.NodeRunRow).where(models.NodeRunRow.graph_id == graph_id))).all()
        self._graphs[graph_id] = (row.patient_id, row.experiment)
        graph = store.load_graph(row)
        by_node = {r.node_id: store.load_node_run(r) for r in runs}
        return RunState(
            graph=graph, snapshot=Snapshot.model_validate(row.snapshot), status=GraphStatus(row.status),
            runs={n.node_id: by_node[n.node_id] for n in graph.nodes},
        )

    async def load_outputs(self, output_ids: list[str]) -> list[OutputBase]:
        if not output_ids:
            return []
        async with self.sessionmaker() as s:
            rows = (await s.scalars(select(models.Output).where(models.Output.output_id.in_(output_ids)))).all()
        by_id = {r.output_id: store.load_output(r) for r in rows}
        return [by_id[i] for i in output_ids]  # KeyError for a missing output, like the in-memory store

    async def lookup_cache(self, scope: CacheScope, cache_key: str) -> CachedRun | None:
        """Newest done/cached run with this key in this patient's encounter whose node outputs all exist.

        Never across encounters, never for encounter-less scope, never a failed run or a checkpoint
        (they carry no cache_key), never staff edits (origin must be `node`), never an experiment graph.
        """
        if scope.encounter_id is None:
            return None
        r, g = models.NodeRunRow, models.Graph
        async with self.sessionmaker() as s:
            runs = (
                await s.scalars(
                    select(r).join(g, g.graph_id == r.graph_id)
                    .where(g.patient_id == scope.patient_id, g.encounter_id == scope.encounter_id, ~g.experiment,
                           r.cache_key == cache_key, r.status.in_([str(x) for x in REUSABLE]))
                    .order_by(r.finished_at.desc().nulls_last()).limit(CACHE_CANDIDATES)
                )
            ).all()
            for run in runs:
                ids = list(run.output_ids or [])
                if not ids:
                    continue
                rows = (
                    await s.scalars(select(models.Output).where(models.Output.output_id.in_(ids),
                                                                models.Output.origin == "node"))
                ).all()
                by_id = {o.output_id: store.load_output(o) for o in rows}
                if all(i in by_id for i in ids):
                    return CachedRun(run=store.load_node_run(run), outputs=[by_id[i] for i in ids])
        return None

    # ------------------------------------------------------------ writes (fenced)

    async def _graph(self, s: AsyncSession, graph_id: str) -> tuple[str, bool]:
        """(patient_id, experiment) of a graph."""
        if graph_id not in self._graphs:
            if len(self._graphs) > 10_000:
                self._graphs.clear()  # a small cache; never needed for correctness
            row = (await s.execute(select(models.Graph.patient_id, models.Graph.experiment)
                                   .where(models.Graph.graph_id == graph_id))).one()
            self._graphs[graph_id] = (row.patient_id, row.experiment)
        return self._graphs[graph_id]

    async def _node_updated(self, s: AsyncSession, run: NodeRun, *, waiting: bool = False) -> None:
        """node_updated (and checkpoint_waiting) for a live graph; nothing for an experiment."""
        patient_id, experiment = await self._graph(s, run.graph_id)
        if experiment:
            return
        await events.node_updated(s, patient_id=patient_id, graph_id=run.graph_id, node_id=run.node_id)
        if waiting:
            await events.checkpoint_waiting(s, patient_id=patient_id, graph_id=run.graph_id, node_id=run.node_id)

    @staticmethod
    async def _lock_run(s: AsyncSession, run: NodeRun) -> models.NodeRunRow:
        row = await s.scalar(
            select(models.NodeRunRow)
            .where(models.NodeRunRow.graph_id == run.graph_id, models.NodeRunRow.node_id == run.node_id)
            .with_for_update()
        )
        if row is None:
            raise KeyError(f"{run.graph_id}:{run.node_id}")
        return row

    @staticmethod
    async def _set_status(s: AsyncSession, graph_id: str, status: GraphStatus) -> None:
        await s.scalar(select(models.Graph.graph_id).where(models.Graph.graph_id == graph_id).with_for_update())
        await s.execute(update(models.Graph).where(models.Graph.graph_id == graph_id).values(status=str(status)))

    @staticmethod
    def _copy(row: models.NodeRunRow, run: NodeRun) -> None:
        row.status = str(run.status)
        row.cache_key = run.cache_key
        row.output_ids = list(run.output_ids)
        row.gateway_call_ids = list(run.gateway_call_ids)
        row.started_at = run.started_at
        row.finished_at = run.finished_at
        row.error = run.error

    async def set_graph_status(self, claim: Claim, status: GraphStatus) -> None:
        async with self.sessionmaker() as s, s.begin():
            await self._fence(s, claim)
            await self._set_status(s, claim.graph_id, status)
            await self._still_live(s, claim)

    async def start_node(self, claim: Claim, run: NodeRun) -> None:
        self._same_graph(claim, run)
        async with self.sessionmaker() as s, s.begin():
            await self._fence(s, claim)
            self._copy(await self._lock_run(s, run), run)
            await self._node_updated(s, run)
            await self._still_live(s, claim)

    async def finish_node(self, claim: Claim, run: NodeRun, outputs: list[OutputBase], *,
                          graph_status: GraphStatus | None = None) -> None:
        self._same_graph(claim, run, outputs)
        async with self.sessionmaker() as s, s.begin():
            await self._fence(s, claim)
            row = await self._lock_run(s, run)
            now = store.now()
            for o in outputs:
                s.add(store.output_row(o, origin="node", created_at=now, cache_key=run.cache_key))
            self._copy(row, run)
            if graph_status is not None:
                await self._set_status(s, run.graph_id, graph_status)
            await self._node_updated(s, run)
            await self._still_live(s, claim)

    async def open_checkpoint(self, claim: Claim, run: NodeRun) -> None:
        self._same_graph(claim, run)
        async with self.sessionmaker() as s, s.begin():
            await self._fence(s, claim)
            patient_id, experiment = await self._graph(s, run.graph_id)
            if not experiment:
                await store.lock_patient(s, patient_id)
            self._copy(await self._lock_run(s, run), run)  # the checkpoint run before the graph row, like decide()
            await self._set_status(s, run.graph_id, GraphStatus.WAITING_CONFIRMATION)
            waiting = await is_current_attempt(s, run.graph_id) and not await pharmacy_review_is_stale(s, run.graph_id)
            changed = False
            if not experiment and waiting:
                scope = await workflow_state.managed_graph_scope(s, run.graph_id)
                if scope is not None:
                    _, encounter_id = scope
                    changed = await workflow_state.reconcile_encounter(s, encounter_id, emit=False)
                    waiting = bool(await s.scalar(select(
                        workflow_state.actionable_review(encounter_id, run.graph_id, run.node_id),
                    )))
            await self._node_updated(s, run, waiting=waiting)
            if changed:
                await events.workflow_updated(s, patient_id=patient_id)
            await self._still_live(s, claim)

    # ------------------------------------------------------------ giving up on a graph

    async def give_up(self, graph_id: str, owner: str, *, attempts: int, error: str) -> bool:
        """Mark a graph whose runs keep failing as failed, with an audit entry, under a fresh lease.

        False (nothing written) when another worker holds a live lease or the graph is no longer runnable.
        """
        claim = await self.claim(graph_id, owner)
        if claim is None:
            return False
        try:
            async with self.sessionmaker() as s, s.begin():
                await self._fence(s, claim)
                row = await s.scalar(select(models.Graph).where(models.Graph.graph_id == graph_id).with_for_update())
                if row.status not in (str(GraphStatus.COMPILED), str(GraphStatus.RUNNING)):
                    return False
                await s.execute(update(models.Graph).where(models.Graph.graph_id == graph_id)
                                .values(status=str(GraphStatus.FAILED)))
                store.audit(s, actor_id=None, action="graph_run_failed", patient_id=row.patient_id, target_id=graph_id,
                            attempts=attempts, error=error[:200], experiment=row.experiment)
                await self._still_live(s, claim)
            return True
        finally:
            await self.release(claim)
