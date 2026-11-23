"""The Model Gateway, wired for the backend runtime.

- `PostgresCallSink`: the Gateway call log (R70) in `gateway_calls`. `start` commits in its own
  session before any request leaves; `finish` is a conditional update (only while the outcome is
  unset), so repeating it is harmless, and a `finish` with no start row is a no-op (logged at debug).
- `S3FileResolver`: image bytes for the Gateway, read only after checking that the file is the
  patient's (the same lookup the upload path uses). Storage or database outage: transient
  (`FileStorageUnavailable`); ownership or integrity: terminal (`FileRefused`).
- `GatewayModelPort`: medx_graph's ModelPort over `medx_gateway.tasks.run_node`.
- `register_rules`: the graph's rules handlers (vitals and labs, Red-flag, Pharma Agent) as Gateway rules
  Providers.
- `runtime_profile`: the ProviderProfile from `gateway.list_providers()`. With no model Provider
  configured, model slots keep a placeholder ref the Gateway doesn't know, so those nodes fail as
  `unsupported` and rules nodes still run. `build_runtime` allows that only with MEDX_RUNTIME_RULES_ONLY
  (or, with a warning, in dev); `missing_model_slots` finds it.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from functools import partial
from typing import Any

from botocore.client import BaseClient
from botocore.exceptions import BotoCoreError, ClientError
from medx_contracts.common import FileRef
from medx_contracts.graph import GraphNode, ProviderRef
from medx_contracts.model_io import AbstainResponse, RunContext
from medx_contracts.nodes import NodeKind, ProviderKind, ReasoningTask
from medx_gateway import CallAttempt, CallLink, CallOutcome, Gateway, GatewayError, GatewaySettings, run_node
from medx_gateway.files import FileRefused, FileStorageUnavailable
from medx_graph import (
    CallBudget,
    FailureKind,
    ModelResult,
    NodeFailure,
    NodeResult,
    ProviderProfile,
    demo_profile,
    model_failure,
    profile_from_providers,
)
from medx_graph.compiler import slot
from medx_graph.nodes import pharma, red_flag, vitals
from medx_graph.nodes.ddinter import DDInterIndex
from medx_graph.nodes.fest import FestIndex
from medx_graph.nodes.tmt import Catalogue
from sqlalchemy import update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .. import models, storage
from ..api.patients import owned_file

log = logging.getLogger("medx_backend.runtime.gateway")


# ---------------------------------------------------------------- call log


class PostgresCallSink:
    """medx_gateway.CallSink on the `gateway_calls` table. Each call uses its own session."""

    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self.sessionmaker = sessionmaker

    async def start(self, attempt: CallAttempt) -> None:
        async with self.sessionmaker() as s:
            s.add(models.GatewayCall(
                call_id=attempt.call_id, started_at=attempt.started_at, graph_id=attempt.graph_id,
                node_id=attempt.node_id, node_run_id=attempt.node_run_id, voice_session_id=attempt.voice_session_id,
                provider_name=attempt.provider_name[:200],
                provider_kind=str(attempt.provider_kind) if attempt.provider_kind else None,
                revision=attempt.revision, egress=attempt.egress, attempt=attempt.model_dump(mode="json"),
            ))
            await s.commit()  # durable before the Gateway sends anything; a duplicate call_id raises

    async def finish(self, call_id: str, outcome: CallOutcome) -> None:
        g = models.GatewayCall
        async with self.sessionmaker() as s:
            result = await s.execute(
                update(g).where(g.call_id == call_id, g.status.is_(None))
                .values(status=str(outcome.status), finished_at=outcome.finished_at,
                        outcome=outcome.model_dump(mode="json"))
            )
            await s.commit()  # a repeat finds the outcome already set and changes nothing
        if result.rowcount == 0:
            # Already finished, or never started (its start failed): either way nothing to record. The call
            # path must not fail on the log, so this is not an error.
            log.debug("call log finish changed nothing (already finished or never started)")


# ---------------------------------------------------------------- files


class S3FileResolver:
    """medx_gateway.files.FileResolver on the backend's object storage."""

    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], s3: BaseClient) -> None:
        self.sessionmaker = sessionmaker
        self.s3 = s3

    async def read(self, patient_id: str, file: FileRef, *, max_bytes: int) -> bytes:
        try:
            async with self.sessionmaker() as s:
                row = await owned_file(s, patient_id, file)
        except (SQLAlchemyError, OSError, TimeoutError) as e:
            raise FileStorageUnavailable(f"file records unavailable ({type(e).__name__})") from e
        if row is None:
            raise FileRefused("the file is not an upload of this patient (or its sha256 differs)")
        bucket, key = storage.split_uri(row.uri)

        def fetch() -> bytes:
            obj = self.s3.get_object(Bucket=bucket, Key=key, Range=f"bytes=0-{max_bytes}")
            body = obj["Body"]
            try:
                return body.read(max_bytes + 1)
            finally:
                body.close()

        try:
            data = await asyncio.to_thread(fetch)
        except ClientError as e:
            status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode") or 0
            code = e.response.get("Error", {}).get("Code", "")
            if status >= 500 or status == 429 or code in ("SlowDown", "RequestTimeout", "ServiceUnavailable"):
                raise FileStorageUnavailable(f"storage error {status or code}") from e
            raise FileRefused(f"storage refused the read ({code or status})") from e
        except (BotoCoreError, OSError) as e:  # connection, endpoint or read timeout
            raise FileStorageUnavailable(f"storage unreachable ({type(e).__name__})") from e
        if len(data) <= max_bytes and hashlib.sha256(data).hexdigest() != row.sha256:
            raise FileRefused("stored bytes do not match the recorded sha256")
        return data


# ---------------------------------------------------------------- model port


UNSUPPORTED_CODES = frozenset({"unknown_provider", "no_rule_handler", "no_file_resolver"})
"""Gateway codes that mean "nothing can serve this node here": the node fails as unsupported."""


class GatewayModelPort:
    """medx_graph.ports.ModelPort over the Model Gateway."""

    def __init__(self, gateway: Gateway) -> None:
        self.gateway = gateway

    async def run_node(self, provider: ProviderRef, ctx: RunContext, inputs: list, *, max_calls: int = 2,
                       call_id_sink: list[str] | None = None) -> ModelResult:
        link = CallLink(node_run_id=f"{ctx.graph_id}:{ctx.node_id}")
        try:
            res = await run_node(self.gateway, provider, ctx, inputs, call_id_sink=call_id_sink, link=link,
                                 max_calls=max_calls)
        except GatewayError as e:
            problem = model_failure(e)
            if e.code in UNSUPPORTED_CODES:
                problem.kind = FailureKind.UNSUPPORTED
            return ModelResult(problem=problem, call_ids=list(e.call_ids))
        if res.problems:
            failure = NodeFailure(FailureKind.INVALID_OUTPUT, "; ".join(res.problems), call_ids=list(res.call_ids),
                                  attempts=max(len(res.call_ids), 1))
            return ModelResult(call_ids=list(res.call_ids), problem=failure)
        return ModelResult(outputs=list(res.outputs), abstained=isinstance(res.response, AbstainResponse),
                           call_ids=list(res.call_ids))


# ---------------------------------------------------------------- rules and profile


def _rule(handler, name: str, version: str):
    """A medx_graph rules handler as a Gateway RuleHandler `(ctx, inputs) -> outputs`."""

    async def run(ctx: RunContext, inputs: list) -> list:
        node = GraphNode(node_id=ctx.node_id, kind=ctx.kind, task=ctx.task,
                         provider=ProviderRef(kind=ProviderKind.RULES, name=name, model_version=version))
        res = await handler(node, ctx, inputs, CallBudget())
        if isinstance(res, NodeResult):
            return res.outputs
        raise RuntimeError(f"{res.kind}: {res.message}")  # the Gateway records it as a failed rules attempt

    return run


def register_rules(gateway: Gateway, *, catalogue: Catalogue | None = None,
                   fest: FestIndex | None = None, ddinter: DDInterIndex | None = None) -> None:
    """Register the graph's rules handlers on the Gateway (rules:vitals, rules:redflag and rules:pharma).

    The Executor runs them in process through `medx_graph.default_registry`; registering them here lists
    them in `gateway.list_providers()` with their rule-set versions and lets the Gateway serve them too.
    """
    gateway.register_rule(vitals.PROVIDER_NAME, _rule(vitals.run_vitals_labs, vitals.PROVIDER_NAME, vitals.RULES_VERSION),
                          revision=vitals.RULES_VERSION, tasks_=[NodeKind.READER_VITALS_LABS.value])
    gateway.register_rule(red_flag.PROVIDER_NAME,
                          _rule(red_flag.run_red_flag, red_flag.PROVIDER_NAME, red_flag.RULE_SET_VERSION),
                          revision=red_flag.RULE_SET_VERSION, tasks_=[NodeKind.RED_FLAG.value])
    version = pharma.rules_version(catalogue, fest, ddinter)
    pharma_handler = partial(pharma.run_pharma, catalogue=catalogue, fest=fest, ddinter=ddinter)
    gateway.register_rule(pharma.PROVIDER_NAME, _rule(pharma_handler, pharma.PROVIDER_NAME, version),
                          revision=version, tasks_=[NodeKind.PHARMA_AGENT.value])


MODEL_SLOTS: list[tuple[NodeKind, ReasoningTask | None]] = [
    (NodeKind.READER_TEXT, None),
    (NodeKind.REASONING, ReasoningTask.DEPARTMENT),
    (NodeKind.REASONING, ReasoningTask.CARE),
    (NodeKind.READER_CXR, None),
]


def runtime_profile(gateway: Gateway, model_provider: str | None = None, *,
                    catalogue: Catalogue | None = None, fest: FestIndex | None = None,
                    ddinter: DDInterIndex | None = None) -> ProviderProfile:
    """The profile the runtime compiles with, from what the Gateway serves.

    Text and Reasoning slots get `model_provider` (default: the first own-model Provider; an
    external Provider is used only when named). Reader: CXR gets a specialist Provider if one is
    configured. Every other Provider that serves a slot is an approved alternative for Regenerate.
    Slots nothing serves keep `demo_profile()`'s placeholders (an own-model ref the Gateway doesn't
    know), so graphs still compile and those nodes fail as unsupported.
    """
    providers = [p for p in gateway.list_providers() if p.kind is not ProviderKind.RULES]
    if model_provider is None:
        own = [p for p in providers if p.kind is ProviderKind.OWN_MODEL and p.supports(NodeKind.READER_TEXT)]
        model_provider = own[0].name if own else None
    defaults: dict[str, str] = {}
    approved: dict[str, list[str]] = {}
    for kind, task in MODEL_SLOTS:
        key = slot(kind, task)
        serving = [p for p in providers if p.supports(kind, task)]
        if kind is NodeKind.READER_CXR:
            chosen = next((p.name for p in serving if p.kind is ProviderKind.SPECIALIST_MODEL), None)
        else:
            chosen = model_provider if any(p.name == model_provider for p in serving) else None
        if chosen is not None:
            defaults[key] = chosen
        others = [p.name for p in serving if p.name != chosen]
        if others:
            approved[key] = others
    if model_provider is not None and not any(p.name == model_provider for p in providers):
        log.warning("MEDX_RUNTIME_MODEL_PROVIDER names a Provider the Gateway does not serve")
    base = dict(demo_profile().defaults)
    pharma_slot = slot(NodeKind.PHARMA_AGENT)
    version = pharma.rules_version(catalogue, fest, ddinter)
    base[pharma_slot] = base[pharma_slot].model_copy(update={"model_version": version})
    return profile_from_providers("runtime", providers, defaults, approved=approved, base=base)


# The slots a T1/T2 graph can't do without. Reader: CXR may be missing (imaging runs as unsupported).
REQUIRED_SLOTS = [slot(kind, task) for kind, task in MODEL_SLOTS if kind is not NodeKind.READER_CXR]


def missing_model_slots(gateway: Gateway, profile: ProviderProfile) -> list[str]:
    """Required slots whose default Provider the Gateway doesn't serve (a `demo_profile` placeholder)."""
    served = {p.name for p in gateway.list_providers()}
    return [key for key in REQUIRED_SLOTS if (ref := profile.defaults.get(key)) is None or ref.name not in served]


def build_gateway(sessionmaker: async_sessionmaker[AsyncSession], s3: BaseClient,
                  settings: GatewaySettings | None = None, *, catalogue: Catalogue | None = None,
                  fest: FestIndex | None = None, ddinter: DDInterIndex | None = None, **kw: Any) -> Gateway:
    """The Gateway from MEDX_GATEWAY_* settings, logging to Postgres and reading images from S3."""
    gateway = Gateway.from_settings(settings, sink=PostgresCallSink(sessionmaker),
                                    file_resolver=S3FileResolver(sessionmaker, s3), **kw)
    register_rules(gateway, catalogue=catalogue, fest=fest, ddinter=ddinter)
    return gateway


def rules_only_gateway(sink: Any = None, *, catalogue: Catalogue | None = None,
                       fest: FestIndex | None = None, ddinter: DDInterIndex | None = None) -> Gateway:
    """A Gateway with only the graph's rules Providers (no model Provider, no network)."""
    from medx_gateway import MemoryCallSink, ProviderRegistry

    gateway = Gateway(ProviderRegistry([]), sink or MemoryCallSink())
    register_rules(gateway, catalogue=catalogue, fest=fest, ddinter=ddinter)
    return gateway
