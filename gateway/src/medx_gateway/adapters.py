"""Provider adapters (Sem1 R71). `Gateway.dispatch()` picks one by `ProviderConfig.adapter`.

Every adapter takes a `NodeCall` that has already passed the identity, capability and policy checks,
and returns a `NodeResult`:
- vllm / external: OpenAI-compatible chat with guided JSON, validated against the fixed model I/O, one
  repair attempt (`Gateway.structured()`). Checked CXR images go in as image content parts.
- specialist: team-hosted HTTP JSON model. POSTs the checked images and reads back a ReaderResponse
  (Findings). Deterministic, so an invalid reply is not repaired.
- rules: an in-process Python handler registered by name. No network; still logged (egress=False).
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

import httpx
from medx_contracts.common import DataPolicy, stable_hash
from medx_contracts.graph import ProviderRef
from medx_contracts.model_io import RunContext, to_outputs
from medx_contracts.nodes import produces
from medx_contracts.outputs import OutputBase, check_output

from .calllog import CallLink, CallStatus, text_hash
from .errors import (
    GatewayTimeout,
    InvalidOutputError,
    MalformedResponseError,
    ProviderCallError,
)
from .files import Attachment
from .node_io import (
    PROMPT_VERSION,
    NodeResult,
    at_least,
    build_messages,
    decoding_schema,
    id_of,
    node_validator,
    schema_name,
)
from .registry import AdapterKind, NodeTask, ProviderConfig

CONFIG_ERRORS = (httpx.UnsupportedProtocol, httpx.InvalidURL)
"""Transport errors that mean the Provider is misconfigured: terminal, not a connection failure."""


def http_transient(status: int) -> bool:
    """HTTP statuses worth one more attempt: 408, 429 and 5xx."""
    return status >= 500 or status in (408, 429)

if TYPE_CHECKING:
    from .gateway import Gateway


@dataclass
class NodeCall:
    """One node run, after the Gateway's checks."""

    provider: str | ProviderRef
    """As the caller gave it (chat() re-resolves it with the ref's params)."""
    config: ProviderConfig
    params: dict[str, Any]
    pinned: str | None
    ctx: RunContext
    inputs: list
    policy: DataPolicy
    attachments: list[Attachment]
    link: CallLink
    call_id_sink: list[str] | None = None
    max_calls: int | None = None
    """HTTP calls this dispatch may make, the repair included (None = default, 2 for chat adapters)."""


class Adapter(Protocol):
    async def run(self, gateway: Gateway, call: NodeCall) -> NodeResult: ...


class ChatAdapter:
    """vllm and external: OpenAI-compatible chat (the external allowlist is checked in resolve())."""

    async def run(self, gateway: Gateway, call: NodeCall) -> NodeResult:
        ctx, inputs = call.ctx, call.inputs
        res = await gateway.structured(
            call.provider,
            build_messages(ctx.kind, ctx.task, inputs),
            validate=node_validator(ctx, inputs),
            schema=decoding_schema(ctx.kind, ctx.task, [id_of(x) for x in inputs]),
            schema_name=schema_name(ctx.kind, ctx.task),
            inputs=inputs,
            attachments=call.attachments,
            params={"prompt_version": PROMPT_VERSION},
            prompt_revision=PROMPT_VERSION,
            link=call.link,
            call_id_sink=call.call_id_sink,
            max_calls=call.max_calls,
        )
        outputs, problems = to_outputs(res.value, ctx, inputs)
        return NodeResult(outputs=outputs, problems=problems, response=res.value, call_ids=res.call_ids,
                          latency_ms=res.latency_ms, usage=res.usage, prompt_revision=PROMPT_VERSION)


def _body_text(resp: httpx.Response) -> str | None:
    try:
        return resp.text
    except (UnicodeDecodeError, LookupError, httpx.ResponseNotRead):
        return None


def _scope(gateway: Gateway, call: NodeCall, *, egress: bool, prompt_sha256: str):
    return gateway.scope(call.config, link=call.link, inputs=call.inputs, pinned=call.pinned, policy=call.policy,
                         params=call.params, prompt_sha256=prompt_sha256, attachments=call.attachments,
                         egress=egress, sinks=[call.call_id_sink])


class SpecialistAdapter:
    """Team-hosted HTTP JSON model.

    Request (POST to the Provider's base_url):
        {"task": "reader_cxr", "model": ..., "revision": ..., "input_ids": [...],
         "images": [{"item_id", "content_type", "sha256", "data_base64"}]}
    Reply (200, JSON): a ReaderResponse, e.g.
        {"status": "ok", "summary": "...", "findings": [{"label", "status", "detail", "evidence"}], "cites": [...]}
    """

    async def run(self, gateway: Gateway, call: NodeCall) -> NodeResult:
        cfg, ctx, inputs = call.config, call.ctx, call.inputs
        meta = {"task": str(NodeTask(kind=ctx.kind, task=ctx.task)), "model": cfg.model, "revision": cfg.revision,
                "input_ids": [id_of(x) for x in inputs]}
        images = [{"item_id": a.item_id, "content_type": a.content_type, "sha256": a.sha256} for a in call.attachments]
        body = {**meta, "images": [{**m, "data_base64": a.base64()} for m, a in zip(images, call.attachments,
                                                                                     strict=True)]}
        headers = dict(cfg.headers)
        if cfg.api_key:
            headers["Authorization"] = f"Bearer {cfg.api_key.get_secret_value()}"

        async with _scope(gateway, call, egress=True, prompt_sha256=stable_hash({**meta, "images": images})) as att:
            async with gateway.limit(cfg):
                att.sent()
                try:
                    resp = await gateway.http().post(cfg.base_url, json=body, headers=headers, timeout=cfg.timeout_s)
                except httpx.TimeoutException:
                    raise att.fail(CallStatus.TIMEOUT, f"no answer within {cfg.timeout_s}s", "timeout",
                                   GatewayTimeout) from None
                except CONFIG_ERRORS as e:
                    raise att.fail(CallStatus.ERROR, f"configuration error: {type(e).__name__}", "config_error",
                                   ProviderCallError, str(e), False) from None
                except httpx.HTTPError as e:
                    raise att.fail(CallStatus.ERROR, type(e).__name__, "connection_error", ProviderCallError, str(e),
                                   True) from None
                finally:
                    att.received()
            code = resp.status_code
            if 300 <= code < 400:
                raise att.fail(CallStatus.ERROR, f"HTTP {code} (redirect refused)", "redirect_refused",
                               ProviderCallError, _body_text(resp), False)
            if code != 200:
                raise att.fail(CallStatus.ERROR, f"HTTP {code}", f"http_{code}", ProviderCallError, _body_text(resp),
                               http_transient(code))
            text = _body_text(resp)
            if text is None:
                raise att.fail(CallStatus.INVALID_OUTPUT, "malformed response: body is not text",
                               "malformed_response", MalformedResponseError)
            done = {"response_sha256": text_hash(text)}
            response, problem = node_validator(ctx, inputs)(text)
            if problem is not None:
                raise att.fail(CallStatus.INVALID_OUTPUT, problem.summary, problem.code, InvalidOutputError,
                               problem.detail, **done)
            outputs, problems = to_outputs(response, ctx, inputs)
            att.done(CallStatus.OK, **done)
        return NodeResult(outputs=outputs, problems=problems, response=response, call_ids=[att.call_id],
                          latency_ms=att.latency or 0.0)


class RulesAdapter:
    """In-process rules handler: (ctx, inputs) -> outputs. Checked like model outputs before they are returned."""

    async def run(self, gateway: Gateway, call: NodeCall) -> NodeResult:
        cfg, ctx, inputs = call.config, call.ctx, call.inputs
        handler = gateway.rule_handler(cfg.name)
        prompt_sha256 = stable_hash({"rule": cfg.name, "revision": cfg.revision,
                                     "input_ids": [id_of(x) for x in inputs]})
        async with _scope(gateway, call, egress=False, prompt_sha256=prompt_sha256) as att:
            att.sent()
            try:
                out = handler(ctx, list(inputs))
                if inspect.isawaitable(out):
                    out = await out
                outputs = list(out)
            except Exception as e:
                raise att.fail(CallStatus.ERROR, f"rule handler raised {type(e).__name__}", "rule_error",
                               ProviderCallError, str(e), False) from e
            finally:
                att.received()

            allowed = produces(ctx.kind, cfg.kind, ctx.task)
            problems: list[str] = []
            codes: set[str] = set()
            bad = [o for o in outputs if not isinstance(o, OutputBase)]
            if bad:
                problems.append(f"handler returned {type(bad[0]).__name__}, not an output")
                codes.add("not_an_output")
            outputs = at_least([o for o in outputs if isinstance(o, OutputBase)], call.policy)  # inherit the policy
            for o in outputs:
                if o.output_type not in allowed:
                    problems.append(f"{o.output_id}: {o.output_type} is not an output of {ctx.kind}")
                    codes.add("output_type_not_allowed")
                if (o.graph_id, o.node_id) != (ctx.graph_id, ctx.node_id):
                    problems.append(f"{o.output_id}: graph_id / node_id do not match the node")
                    codes.add("wrong_node")
                found = check_output(o, inputs)
                if found:
                    problems += found
                    codes.add("check_output")
            if problems:
                raise att.fail(CallStatus.INVALID_OUTPUT, "rules output: " + ", ".join(sorted(codes)),
                               "invalid_output", InvalidOutputError, "; ".join(problems))
            att.done(CallStatus.OK)
        return NodeResult(outputs=outputs, problems=[], call_ids=[att.call_id], latency_ms=att.latency or 0.0)


ADAPTERS: dict[AdapterKind, Adapter] = {
    AdapterKind.VLLM: ChatAdapter(),
    AdapterKind.EXTERNAL: ChatAdapter(),
    AdapterKind.SPECIALIST: SpecialistAdapter(),
    AdapterKind.RULES: RulesAdapter(),
}
