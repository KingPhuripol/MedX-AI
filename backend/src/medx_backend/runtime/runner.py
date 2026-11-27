"""`Runtime`: the in-process Case Graph worker, started in the app lifespan.

Each tick it:
1. compiles every ready compile job (medx_backend.runtime.jobs), one patient at a time;
2. finds graphs that are `compiled` or `running` with no live lease (new graphs, Regenerate
   children, and graphs whose worker died: an expired lease is reclaimed) and runs each with
   `medx_graph.execute` as an asyncio task.
3. reconciles managed work from committed runtime state in separate, patient-locked transactions.

A tick runs when woken (the compile trigger after an item is saved, a Regenerate) and every
`scan_s` seconds anyway, so neither a lost wake-up nor a crash loses work. Several processes may
run a Runtime on the same database: jobs are claimed with FOR UPDATE SKIP LOCKED and graphs with
the lease, so nothing runs twice. Model dispatch is at least once across a crash (graph/README).

A graph run that fails unexpectedly (an exception out of `execute`, not a node failure) gets a
`graph_retries` row: one more attempt and a backoff time. The scan skips the graph until then and
takes graphs in order of when they became eligible, so a broken graph can't starve newer ones.
After MAX_GRAPH_ATTEMPTS the graph is marked failed with a `graph_run_failed` audit entry.

`stop()` cancels the loop and the graph tasks and waits for them, up to `stop_timeout_s`; then it
gives up with a warning. A cancelled run writes nothing more, releases its lease, and is picked up
again by the next worker's scan.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
import uuid

from medx_contracts.graph import GraphStatus
from medx_graph import ExecutorConfig, NodeRunner, ProviderProfile, execute
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .. import models, store, workflow_state
from ..pharmacy import PharmacyReferences, load_pharmacy
from .jobs import DONE, FAILED, compile_next, retry_backoff
from .runstore import PostgresRunStore

log = logging.getLogger("medx_backend.runtime")

RUNNABLE = (str(GraphStatus.COMPILED), str(GraphStatus.RUNNING))
MAX_GRAPH_ATTEMPTS = 5
"""Unexpected failures of one graph's run before it is marked failed."""


def default_owner() -> str:
    return f"{socket.gethostname()[:60]}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


class Runtime:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        runner: NodeRunner,
        profile: ProviderProfile,
        *,
        lease_s: float = 30.0,
        scan_s: float = 5.0,
        max_graphs: int = 4,
        executor: ExecutorConfig | None = None,
        owner: str | None = None,
        on_stop=None,
        stop_timeout_s: float = 15.0,
    ) -> None:
        self.sessionmaker = sessionmaker
        self.runner = runner
        self.profile = profile
        self.mode = "models"  # "rules_only" or "missing_models" (dev only), set by build_runtime; /health/ready reports it
        self.store = PostgresRunStore(sessionmaker, lease_s=lease_s)
        self.scan_s = scan_s
        self.executor = executor or ExecutorConfig()
        self.owner = owner or default_owner()
        self.tasks: dict[str, asyncio.Task] = {}
        self._graph_slots = asyncio.Semaphore(max_graphs)
        self._wake = asyncio.Event()
        self._loop: asyncio.Task | None = None
        self._tick_lock = asyncio.Lock()
        self._workflow_cursor = ""
        self._on_stop = on_stop
        self.stop_timeout_s = stop_timeout_s

    # ------------------------------------------------------------ lifecycle

    def start(self) -> None:
        if self._loop is None:
            self._loop = asyncio.create_task(self._run(), name="medx-runtime")

    async def stop(self) -> None:
        """Cancel the loop and the graph runs, and wait for them up to `stop_timeout_s` in all."""
        loop, self._loop = self._loop, None
        tasks = list(self.tasks.values())
        if loop is not None:
            loop.cancel()
            tasks.append(loop)
        for t in tasks:
            t.cancel()
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=self.stop_timeout_s)
            if pending:
                log.warning("runtime stop: %d task(s) still running after %.0f s; giving up on them",
                            len(pending), self.stop_timeout_s)
        if self._on_stop is not None:
            try:
                await asyncio.wait_for(self._on_stop(), self.stop_timeout_s)
            except TimeoutError:
                log.warning("runtime stop: closing the Gateway took longer than %.0f s", self.stop_timeout_s)

    def wake(self) -> None:
        """A hint that there may be new work. Losing it costs at most one scan interval."""
        self._wake.set()

    async def trigger(self, patient_id: str, item_id: str) -> None:
        """The compile trigger (medx_backend.compile_trigger): only a wake-up; the job is already saved."""
        self.wake()

    async def _run(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # the database may be down; the next scan tries again
                log.exception("runtime tick failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self.scan_s)
            self._wake.clear()

    # ------------------------------------------------------------ one round of work

    async def tick(self) -> list[str]:
        """Compile ready jobs, then start every runnable graph not already running here. Returns started ids."""
        async with self._tick_lock:
            self._wake.clear()
            while (done := await compile_next(self.sessionmaker, self.profile)) is not None:
                if done.status == DONE:
                    self.launch(done.graph_id)
                elif done.status == FAILED:
                    await self._repair_failed_work(done.graph_id)
            started = []
            for graph_id in await self.runnable():
                if self.launch(graph_id):
                    started.append(graph_id)
            self._workflow_cursor = await workflow_state.reconcile_workflows(
                self.sessionmaker, after_id=self._workflow_cursor,
            )
            return started

    async def runnable(self) -> list[str]:
        """Graphs to run: compiled or running, with no live lease (none yet, released, or expired) and past any
        retry backoff, earliest eligible first (created_at, or the backoff time after a failure)."""
        g, lease, retry = models.Graph, models.GraphLease, models.GraphRetry
        live = select(lease.graph_id).where(lease.graph_id == g.graph_id, lease.expires_at > func.clock_timestamp())
        eligible_at = func.coalesce(retry.not_before, g.created_at)
        async with self.sessionmaker() as s:
            rows = await s.scalars(
                select(g.graph_id)
                .outerjoin(retry, retry.graph_id == g.graph_id)
                .where(g.status.in_(RUNNABLE), ~live.exists(),
                       (retry.not_before.is_(None)) | (retry.not_before <= func.clock_timestamp()))
                .order_by(eligible_at, g.graph_id)
                .limit(100)
            )
            return list(rows)

    def launch(self, graph_id: str) -> bool:
        if graph_id in self.tasks:
            return False
        task = asyncio.create_task(self._execute(graph_id), name=f"medx-graph-{graph_id}")
        self.tasks[graph_id] = task
        task.add_done_callback(lambda _t, gid=graph_id: self.tasks.pop(gid, None))
        return True

    async def _execute(self, graph_id: str) -> GraphStatus | None:
        async with self._graph_slots:
            try:
                status = await execute(graph_id, self.store, self.runner, config=self.executor, owner=self.owner)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # the scan retries after a backoff, then gives up
                log.exception("running a graph failed")
                await self._failed(graph_id, e)
                self.wake()
                return None
        if status is not None:
            if status == GraphStatus.FAILED:
                await self._repair_failed_work(graph_id)
            log.info("graph run finished with status %s", status)
            self.wake()
        return status

    async def _failed(self, graph_id: str, error: Exception) -> None:
        """Count an unexpected failure: back off, or mark the graph failed after MAX_GRAPH_ATTEMPTS."""
        r = models.GraphRetry
        try:
            async with self.sessionmaker() as s, s.begin():
                attempts = await s.scalar(
                    insert(r).values(graph_id=graph_id, attempts=1, not_before=func.clock_timestamp(),
                                     error=type(error).__name__)
                    .on_conflict_do_update(index_elements=[r.graph_id],
                                           set_={"attempts": r.attempts + 1, "error": type(error).__name__})
                    .returning(r.attempts)
                )
                await s.execute(
                    r.__table__.update().where(r.graph_id == graph_id)
                    .values(not_before=func.clock_timestamp() + retry_backoff(attempts))
                )
            if attempts >= MAX_GRAPH_ATTEMPTS and await self.store.give_up(
                graph_id, self.owner, attempts=attempts, error=type(error).__name__,
            ):
                await self._repair_failed_work(graph_id)
        except Exception:  # the database may be down too; the lease still keeps others off for a while
            log.exception("recording a failed graph run failed")

    async def _repair_failed_work(self, graph_id: str) -> None:
        try:
            async with self.sessionmaker.begin() as session:
                scope = await workflow_state.managed_graph_scope(session, graph_id)
                if scope is not None:
                    patient_id, encounter_id = scope
                    await store.lock_patient(session, patient_id)
                    await workflow_state.reconcile_encounter(session, encounter_id)
        except Exception as error:  # noqa: BLE001 - the periodic scan repairs failures after a transient error
            log.warning("Could not reconcile failed graph %s (%s)", graph_id, type(error).__name__)

    async def drain(self, *, rounds: int = 20) -> None:
        """Tick and wait for the started runs, until nothing new starts (tests and scripts)."""
        for _ in range(rounds):
            await self.tick()
            if not self.tasks:
                return
            await asyncio.gather(*list(self.tasks.values()), return_exceptions=True)
        self._workflow_cursor = await workflow_state.reconcile_workflows(
            self.sessionmaker, after_id=self._workflow_cursor,
        )


def build_runtime(settings, sessionmaker: async_sessionmaker[AsyncSession], s3, *,
                  references: PharmacyReferences | None = None) -> Runtime:
    """The app's Runtime: Gateway from MEDX_GATEWAY_* (Postgres call log, S3 images), its profile, and
    `default_registry` (the T1, T2 and T3 handlers) over the Gateway.

    Fails loud: a Gateway that can't be built (bad providers file, missing revision) raises, and so does
    no Provider serving Reader: Text and both Reasoning tasks, outside dev. Rules only (model nodes fail
    as unsupported) is something you ask for with MEDX_RUNTIME_RULES_ONLY, never a silent fallback."""
    from medx_graph import default_registry

    from .gateway import (
        GatewayModelPort,
        PostgresCallSink,
        build_gateway,
        missing_model_slots,
        rules_only_gateway,
        runtime_profile,
    )

    refs = references if references is not None else load_pharmacy(settings)
    catalogue, fest, ddinter = refs.catalogue, refs.fest, refs.ddinter
    if catalogue is not None:
        log.info("Pharma Agent catalogue: %s (%s)", catalogue.release, catalogue.fingerprint[:12])
    if fest is not None:
        log.info("Pharma Agent FEST archive: %s (%s)", fest.release, fest.fingerprint[:12])
    if ddinter is not None:
        log.info("Pharma Agent DDInter export: %s (%s)", ddinter.release, ddinter.sha256[:12])
    if settings.runtime_rules_only:
        log.warning("MEDX_RUNTIME_RULES_ONLY is on: model nodes will fail as unsupported")
        gateway = rules_only_gateway(PostgresCallSink(sessionmaker), catalogue=catalogue, fest=fest, ddinter=ddinter)
    else:
        gateway = build_gateway(sessionmaker, s3, catalogue=catalogue, fest=fest, ddinter=ddinter)
    profile = runtime_profile(gateway, settings.runtime_model_provider, catalogue=catalogue, fest=fest, ddinter=ddinter)
    missing = missing_model_slots(gateway, profile)
    if missing and not settings.runtime_rules_only:
        message = (f"no model Provider serves {', '.join(missing)}; configure the Gateway's providers "
                   "(gateway/README.md) or set MEDX_RUNTIME_RULES_ONLY=true")
        if not settings.dev:
            raise RuntimeError(message)
        log.warning("%s (dev: starting anyway, those nodes fail as unsupported)", message)
    runtime = Runtime(
        sessionmaker, default_registry(GatewayModelPort(gateway), catalogue=catalogue, fest=fest, ddinter=ddinter),
        profile,
        lease_s=settings.runtime_lease_seconds, scan_s=settings.runtime_scan_seconds,
        max_graphs=settings.runtime_max_graphs,
        executor=ExecutorConfig(node_deadline_s=settings.runtime_node_deadline_seconds),
        on_stop=gateway.aclose, stop_timeout_s=settings.runtime_stop_timeout_seconds,
    )
    runtime.mode = "rules_only" if settings.runtime_rules_only else "missing_models" if missing else "models"
    return runtime
