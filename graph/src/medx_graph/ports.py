"""What the Executor needs from the outside, as Protocols (S1-R66, S1-R67).

- `RunStore`: the Output Store and run state. The backend implements it on Postgres
  (graphs, node_runs, outputs, events tables); `memory.InMemoryRunStore` implements it for tests.
- `NodeRunner`: runs one node. `nodes.HandlerRegistry` is the implementation.
- `ModelPort`: one model call for a node. The backend adapts the Model Gateway
  (`medx_gateway.tasks.run_node`) to it.

Each `RunStore` method is one unit of work: the backend opens its own session and transaction
inside the method and commits before returning. The Executor calls methods from concurrent
tasks, so no session is ever shared between tasks.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol

from medx_contracts.graph import CaseGraph, GraphNode, GraphStatus, NodeRun, ProviderRef
from medx_contracts.model_io import RunContext
from medx_contracts.outputs import OutputBase
from medx_contracts.snapshot import Snapshot

# ---------------------------------------------------------------- node results


class FailureKind(StrEnum):
    TRANSIENT = "transient"
    """Timeout, connection or 5xx error. The only kind the Executor retries (once, budget permitting)."""
    INVALID_OUTPUT = "invalid_output"
    """The reply could not become valid outputs. Terminal: the Gateway already spent the repair attempt."""
    REFUSED = "refused"
    """The data-policy guard refused the call (R72). Terminal."""
    UNSUPPORTED = "unsupported"
    """No handler for this node kind and Provider, or the Provider is not the one the handler implements. Terminal."""
    INVALID_INPUT = "invalid_input"
    """The node's inputs are not something the handler can work on. Terminal."""
    TIMEOUT = "timeout"
    """The node's overall deadline passed (semaphore wait and retries included). Terminal."""
    ERROR = "error"
    """A bug in a handler (an unexpected exception). Terminal."""


@dataclass
class NodeFailure:
    """A node could not produce outputs. `message` is stored in NodeRun.error, so it must not
    contain patient text: say what failed, not what the data said."""

    kind: FailureKind
    message: str
    call_ids: list[str] = field(default_factory=list)
    """Model Gateway log entries written before the failure (NodeRun.gateway_call_ids)."""
    attempts: int = 1
    """Model attempts this failure used up, e.g. 2 when the Gateway already retried an invalid reply."""


@dataclass
class NodeResult:
    outputs: list[OutputBase]
    call_ids: list[str] = field(default_factory=list)


@dataclass
class CallBudget:
    """What one handler attempt may spend on the Model Gateway (set by the Executor per attempt).

    `max_calls` counts Gateway calls, the repair call included: 2 on a first attempt (one call and
    one repair), 1 after a transient failure (one more call, no repair). `call_ids` is a sink the
    ModelPort appends to as each call starts, so a node that times out or is cancelled mid-call
    still records the call in flight.
    """

    max_calls: int = 2
    call_ids: list[str] = field(default_factory=list)

    @property
    def allow_repair(self) -> bool:
        return self.max_calls >= 2


class NodeRunner(Protocol):
    async def run(self, node: GraphNode, ctx: RunContext, inputs: list, budget: CallBudget) -> NodeResult | NodeFailure:
        """Run one node on its resolved inputs (Snapshot items first, then upstream outputs).

        Build outputs with ids f"{ctx.id_prefix}-...", graph/node ids and produced_at from `ctx`,
        and data_policy = inputs_policy(inputs). The Executor checks them before storing.
        Model-backed handlers pass `budget` on to the ModelPort; rules handlers ignore it.
        """
        ...


# ---------------------------------------------------------------- model port


@dataclass
class ModelResult:
    """What a model-backed node gets back. Mirrors medx_gateway.tasks.NodeResult.

    The adapter maps a Gateway error to `problem` with `model_failure(error)`: TRANSIENT only when
    `error.transient` is true (a timeout or 5xx; an HTTP 401 is not), otherwise by its code. A
    NodeResult whose `problems` is not empty -> INVALID_OUTPUT.
    """

    outputs: list[OutputBase] = field(default_factory=list)
    abstained: bool = False
    """True when the model replied with an AbstainResponse."""
    call_ids: list[str] = field(default_factory=list)
    problem: NodeFailure | None = None


class ModelPort(Protocol):
    async def run_node(self, provider: ProviderRef, ctx: RunContext, inputs: list, *, max_calls: int = 2,
                       call_id_sink: list[str] | None = None) -> ModelResult:
        """One node through the Model Gateway, within a call budget.

        The Gateway adapter calls `medx_gateway.tasks.run_node(gateway, provider, ctx, inputs,
        call_id_sink=call_id_sink, max_calls=max_calls)` and must honour the budget: at most
        `max_calls` HTTP calls, the repair call included, so `max_calls=1` is one call and no repair.
        It appends each call id to `call_id_sink` as the call starts (the Gateway's sink does this),
        so the Executor keeps the ids of a call that was in flight when the node's deadline passed.
        """
        ...


_KIND_BY_CODE: dict[str, FailureKind] = {
    "policy_refused": FailureKind.REFUSED,
    "external_not_allowlisted": FailureKind.REFUSED,
    "input_refused": FailureKind.REFUSED,
    "mixed_patients": FailureKind.REFUSED,
    "local_only_not_allowlisted": FailureKind.REFUSED,
    "raw_content_part_refused": FailureKind.REFUSED,
    "image_refused": FailureKind.REFUSED,
    "unsupported": FailureKind.UNSUPPORTED,
    "revision_mismatch": FailureKind.UNSUPPORTED,
    "revision_unpinned": FailureKind.UNSUPPORTED,
    "prompt_revision_mismatch": FailureKind.UNSUPPORTED,
    "extra_body_mismatch": FailureKind.UNSUPPORTED,
    "kind_mismatch": FailureKind.UNSUPPORTED,
    "unknown_provider": FailureKind.UNSUPPORTED,
    "invalid_output": FailureKind.INVALID_OUTPUT,
    "malformed_response": FailureKind.INVALID_OUTPUT,
}


def model_failure(error: Exception) -> NodeFailure:
    """A NodeFailure for a Gateway error (duck-typed: `transient`, `code`, `call_ids`).

    TRANSIENT only when `error.transient` is true, so the Executor never retries a refusal, an
    auth error (HTTP 401) or an invalid reply. `str(error)` is the Gateway's safe message.
    """
    call_ids = list(getattr(error, "call_ids", []) or [])
    code = str(getattr(error, "code", "") or "")
    if getattr(error, "transient", False):
        kind = FailureKind.TRANSIENT
    elif code in _KIND_BY_CODE:
        kind = _KIND_BY_CODE[code]
    elif code.endswith("_unsupported"):
        kind = FailureKind.UNSUPPORTED
    else:
        kind = FailureKind.ERROR
    return NodeFailure(kind, f"{code or type(error).__name__}: {error}", call_ids=call_ids,
                       attempts=max(len(call_ids), 1))


# ---------------------------------------------------------------- run store


class LeaseLost(RuntimeError):
    """The worker's claim on a graph expired or was taken over. The worker stops without writing."""


@dataclass(frozen=True)
class Claim:
    """A lease on one graph run. Every write takes it, and the store rejects writes from a stale claim.

    The token fences the lease: a write, renewal or release succeeds only while the store's lease
    row still has this token and has not expired. `lease_s` is how long one claim or renewal lasts;
    the Executor renews about every `lease_s / 3`.
    """

    graph_id: str
    owner: str
    token: str
    lease_s: float = 30.0


@dataclass(frozen=True)
class CacheScope:
    """Cache lookups stay inside one patient's encounter."""

    patient_id: str
    encounter_id: str | None


@dataclass
class RunState:
    graph: CaseGraph
    snapshot: Snapshot
    status: GraphStatus
    runs: dict[str, NodeRun]
    """node_id -> latest NodeRun. Every node has one (pending when compiled)."""


@dataclass
class CachedRun:
    """A complete earlier successful run with the same Cache Key, and all of its outputs."""

    run: NodeRun
    outputs: list[OutputBase]


class RunStore(Protocol):
    async def claim(self, graph_id: str, owner: str) -> Claim | None:
        """Take the lease on a graph run, or None if a live lease is held by someone else."""
        ...

    async def renew(self, claim: Claim) -> Claim:
        """Extend the lease by `claim.lease_s`. Raises LeaseLost if the token is no longer current or
        the lease has expired. Returns the claim to use for later writes."""
        ...

    async def release(self, claim: Claim) -> None:
        """Give the lease back, fenced by the token: does nothing if the lease is no longer this claim."""
        ...

    async def load(self, graph_id: str) -> RunState:
        """The graph, its exact Snapshot, its status and its node runs."""
        ...

    async def load_outputs(self, output_ids: list[str]) -> list[OutputBase]:
        """Stored outputs by id, in the order asked. Outputs of earlier graphs are included (cache reuse)."""
        ...

    async def lookup_cache(self, scope: CacheScope, cache_key: str) -> CachedRun | None:
        """The newest done or cached run in this scope with this CacheKey digest whose outputs all exist.

        Never a Human Checkpoint, never staff edits, never a failed run.
        """
        ...

    async def set_graph_status(self, claim: Claim, status: GraphStatus) -> None:
        ...

    async def start_node(self, claim: Claim, run: NodeRun) -> None:
        """Save the node as running (with its cache_key and started_at) and publish node_updated."""
        ...

    async def finish_node(self, claim: Claim, run: NodeRun, outputs: list[OutputBase], *,
                          graph_status: GraphStatus | None = None) -> None:
        """In one transaction: insert `outputs` (new ones only; a cache hit passes []), save `run`,
        set the graph's status to `graph_status` if given, and publish node_updated. Raises LeaseLost
        if `claim` is no longer current. The Executor passes `graph_status=FAILED` with the skipped
        checkpoint, so no subscriber sees the checkpoint skipped while the graph is still running."""
        ...

    async def open_checkpoint(self, claim: Claim, run: NodeRun) -> None:
        """In one transaction: save the checkpoint run as waiting_confirmation, set the graph to
        waiting_confirmation, and publish node_updated and checkpoint_waiting."""
        ...
