"""The Model Gateway: one entry point for every model call.

Per call: resolve the Provider -> data-policy guard (R72) -> request through the OpenAI SDK
(vLLM and external APIs are both OpenAI-compatible) -> validate -> one call-log record (R70).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
import openai
from medx_contracts.common import DataPolicy, stable_hash
from medx_contracts.graph import ProviderRef
from pydantic import ValidationError

from .calllog import CallLog, CallRecord, CallStatus, Usage, new_call_id, now, prompt_hash, text_hash
from .config import GatewaySettings
from .errors import (
    GatewayError,
    GatewayTimeout,
    InvalidOutputError,
    MalformedResponseError,
    PolicyError,
    ProviderCallError,
)
from .policy import check_policy
from .registry import SAMPLING_KEYS, ProviderConfig, ProviderRegistry, build_registry

Messages = list[dict[str, Any]]

MAX_ERROR_CHARS = 500


@dataclass(frozen=True)
class Problem:
    """Why a reply is invalid, in two forms.

    `detail` may quote the reply (rejected values, model text). It is shown to the model on the retry,
    and written to the call log only when log_prompts is on. `summary` is safe to log: error types and
    locations, never values.
    """

    detail: str
    summary: str

    @classmethod
    def from_validation_error(cls, e: ValidationError, known_names: frozenset[str] = frozenset()) -> Problem:
        """Summary keeps pydantic error types, list indexes and location parts in `known_names`
        (e.g. schema_names(schema)). Anything else, such as a model-invented key, becomes `<extra>`."""
        parts = []
        for err in e.errors():
            loc = ".".join(_safe_loc_part(x, known_names) for x in err.get("loc", ())) or "<root>"
            parts.append(f"{err['type']}@{loc}")
        return cls(detail=str(e), summary="validation: " + "; ".join(parts))


def _safe_loc_part(part: Any, known_names: frozenset[str]) -> str:
    if isinstance(part, int):
        return str(part)
    return part if isinstance(part, str) and part in known_names else "<extra>"


def schema_names(schema: Any) -> frozenset[str]:
    """Every name a JSON Schema defines: property names, $defs names, titles and string const / enum values
    (union tags). These are the location parts that can't carry model text."""
    names: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key in ("properties", "$defs"):
                if isinstance(node.get(key), dict):
                    names.update(node[key])
            for key in ("title", "const"):
                if isinstance(node.get(key), str):
                    names.add(node[key])
            names.update(v for v in node.get("enum", []) if isinstance(v, str))
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(schema)
    return frozenset(names)


Validator = Callable[[str], tuple[Any, "Problem | str | None"]]
"""raw reply -> (parsed, None) or (None, problem). A plain-string problem is logged only as 'invalid output'
unless log_prompts is on."""


def _as_problem(p: Problem | str | None) -> Problem | None:
    if p is None or isinstance(p, Problem):
        return p
    return Problem(detail=p, summary="invalid output")


@dataclass
class ChatResult:
    call_id: str
    text: str
    latency_ms: float
    usage: Usage | None
    finish_reason: str | None
    data_policy: DataPolicy
    """The policy the guard used for this request."""
    parsed: Any = None
    error: Problem | None = None
    """Validation problem, when `validate` was given and the reply failed it."""


@dataclass
class StructuredResult:
    value: Any
    raw: str
    call_ids: list[str]
    latency_ms: float
    data_policy: DataPolicy
    """The policy the guard used. Outputs built from this reply must be at least this restrictive."""
    usage: Usage = field(default_factory=Usage)

    @property
    def attempts(self) -> int:
        return len(self.call_ids)


def json_schema_format(name: str, schema: dict) -> dict:
    """`response_format` for guided decoding (vLLM) / structured outputs (OpenAI)."""
    return {"type": "json_schema", "json_schema": {"name": name, "schema": schema}}


def _add_usage(total: Usage, u: Usage | None) -> Usage:
    if u is None:
        return total

    def add(a: int | None, b: int | None) -> int | None:
        return None if a is None and b is None else (a or 0) + (b or 0)

    return Usage(prompt_tokens=add(total.prompt_tokens, u.prompt_tokens),
                 completion_tokens=add(total.completion_tokens, u.completion_tokens),
                 total_tokens=add(total.total_tokens, u.total_tokens))


class Gateway:
    def __init__(self, registry: ProviderRegistry, call_log: CallLog, *,
                 http_client: httpx.AsyncClient | None = None) -> None:
        self.registry = registry
        self.call_log = call_log
        if http_client is not None:
            # Never follow redirects: a 3xx to another host would carry the request body past the
            # destination the policy guard checked.
            http_client.follow_redirects = False
        self._http_client = http_client
        self._clients: dict[str, openai.AsyncOpenAI] = {}
        self._limits: dict[str, asyncio.Semaphore] = {}

    @classmethod
    def from_settings(cls, settings: GatewaySettings | None = None, *,
                      http_client: httpx.AsyncClient | None = None) -> Gateway:
        s = settings or GatewaySettings()
        return cls(build_registry(s), CallLog(s.call_log_path, log_prompts=s.log_prompts), http_client=http_client)

    # ------------------------------------------------------------ providers

    def resolve(self, provider: str | ProviderRef) -> tuple[ProviderConfig, dict[str, Any]]:
        """Registry entry plus the call's own params (from ProviderRef.params)."""
        if isinstance(provider, ProviderRef):
            cfg = self.registry.get(provider.name)
            if provider.kind is not cfg.kind:
                raise GatewayError(f"ProviderRef {provider.name!r} says {provider.kind}, registry says {cfg.kind}")
            return cfg, dict(provider.params)
        return self.registry.get(provider), {}

    def _client(self, cfg: ProviderConfig) -> openai.AsyncOpenAI:
        if cfg.name not in self._clients:
            self._clients[cfg.name] = openai.AsyncOpenAI(
                api_key=cfg.api_key.get_secret_value() if cfg.api_key else "EMPTY",
                base_url=cfg.base_url,
                timeout=cfg.timeout_s,
                max_retries=0,  # retries are the Gateway's / Executor's decision, and each one is logged
                default_headers=cfg.headers or None,
                http_client=self._http_client or openai.DefaultAsyncHttpxClient(follow_redirects=False),
            )
        return self._clients[cfg.name]

    def _limit(self, cfg: ProviderConfig) -> asyncio.Semaphore:
        if cfg.name not in self._limits:
            self._limits[cfg.name] = asyncio.Semaphore(cfg.max_concurrency)
        return self._limits[cfg.name]

    async def aclose(self) -> None:
        for c in self._clients.values():
            await c.close()
        self._clients.clear()

    # ------------------------------------------------------------ calls

    def _log(self, record: CallRecord, *sinks: list[str] | None) -> str:
        call_id = self.call_log.append(record)
        for sink in sinks:
            if sink is not None:
                sink.append(call_id)
        return call_id

    def _error_text(self, safe: str, detail: str | None) -> str:
        """What goes into the log's `error`: provider / model text only with log_prompts on."""
        if self.call_log.log_prompts and detail:
            return f"{safe}: {detail[:MAX_ERROR_CHARS]}"
        return safe

    async def chat(self, provider: str | ProviderRef, messages: Messages, *, inputs: list | tuple = (),
                   data_policy: DataPolicy | None = None, response_format: dict | None = None,
                   params: dict[str, Any] | None = None, validate: Validator | None = None,
                   attempt: int = 1, call_id_sink: list[str] | None = None,
                   _attempt_ids: list[str] | None = None) -> ChatResult:
        """One logged model call. Raises GatewayError subclasses; every outcome writes one record.

        `inputs` are the contract items / outputs the prompt was built from (their policies decide
        where the prompt may go). Free text with no inputs must declare `data_policy`, or it is
        treated as local_only. Each call id is appended to `call_id_sink` as soon as it is logged,
        so the caller keeps it even if this task is cancelled.
        """
        cfg, ref_params = self.resolve(provider)
        if not cfg.is_llm:
            raise GatewayError(f"provider {cfg.name!r} is {cfg.kind}; it runs in-process, not through the Gateway")
        call_params = {**cfg.params, **ref_params, **(params or {})}
        sampling = {k: v for k, v in call_params.items() if k in SAMPLING_KEYS}
        log_params = dict(call_params)
        if response_format:
            log_params["response_format"] = response_format.get("type")
            if "json_schema" in response_format:
                js = response_format["json_schema"]
                log_params["response_schema"] = js.get("name")
                log_params["response_schema_sha256"] = stable_hash(js.get("schema"))
        if cfg.extra_body:
            log_params["extra_body"] = cfg.extra_body

        record = CallRecord(
            call_id=new_call_id(), time=now(), provider_name=cfg.name, provider_kind=cfg.kind, model=cfg.model,
            params=log_params, data_policy=None,
            input_ids=[i for x in inputs if (i := getattr(x, "item_id", None) or getattr(x, "output_id", None))],
            attempt=attempt, prompt_sha256=prompt_hash(messages), prompt_text=messages, status=CallStatus.OK,
        )

        try:
            policy = check_policy(cfg.kind, list(inputs), data_policy)
        except PolicyError as e:
            record.status, record.error = CallStatus.REFUSED, str(e)
            e.call_ids.append(self._log(record, call_id_sink, _attempt_ids))
            raise
        record.data_policy = policy

        kwargs: dict[str, Any] = {"model": cfg.model, "messages": messages, **sampling}
        if response_format:
            kwargs["response_format"] = response_format
        if cfg.extra_body:
            kwargs["extra_body"] = cfg.extra_body

        def fail(status: CallStatus, safe: str, detail: str | None, exc: type[GatewayError]) -> GatewayError:
            record.status, record.error = status, self._error_text(safe, detail)
            return exc(safe, [self._log(record, call_id_sink, _attempt_ids)], detail=detail)

        t0 = time.perf_counter()
        try:
            async with self._limit(cfg):
                t0 = time.perf_counter()
                try:
                    resp = await self._client(cfg).chat.completions.create(**kwargs)
                finally:
                    record.latency_ms = (time.perf_counter() - t0) * 1000
        except asyncio.CancelledError as e:
            record.latency_ms = (time.perf_counter() - t0) * 1000
            record.status, record.error = CallStatus.CANCELLED, "cancelled while waiting for the provider"
            e.gateway_call_ids = [self._log(record, call_id_sink, _attempt_ids)]  # type: ignore[attr-defined]
            raise
        except openai.APITimeoutError:
            raise fail(CallStatus.TIMEOUT, f"no answer within {cfg.timeout_s}s", None, GatewayTimeout) from None
        except openai.APIStatusError as e:
            code = e.status_code
            safe = f"HTTP {code} (redirect refused)" if 300 <= code < 400 else f"HTTP {code}"
            raise fail(CallStatus.ERROR, safe, str(e), ProviderCallError) from None
        except openai.APIError as e:  # connection errors and other SDK errors
            raise fail(CallStatus.ERROR, type(e).__name__, str(e), ProviderCallError) from None
        except Exception as e:  # e.g. JSONDecodeError while the SDK parses a broken 200 body
            raise fail(CallStatus.INVALID_OUTPUT, f"malformed response: {type(e).__name__}", str(e),
                       MalformedResponseError) from e

        # A 200 can still be malformed (no choices, null message): log it, never let it escape raw.
        try:
            choice = resp.choices[0] if resp.choices else None
            message = getattr(choice, "message", None)
            if message is None:
                why = "no choices" if choice is None else "message is null"
                raise fail(CallStatus.INVALID_OUTPUT, f"malformed response: {why}", None, MalformedResponseError)
            text = message.content or ""
            record.response_sha256 = text_hash(text)
            record.response_text = text
            record.finish_reason = getattr(choice, "finish_reason", None)
            u = getattr(resp, "usage", None)
            if u is not None:
                record.usage = Usage(prompt_tokens=u.prompt_tokens, completion_tokens=u.completion_tokens,
                                     total_tokens=u.total_tokens)
        except GatewayError:
            raise
        except Exception as e:
            raise fail(CallStatus.ERROR, f"malformed response: {type(e).__name__}", str(e),
                       MalformedResponseError) from e

        parsed, problem = None, None
        if validate is not None:
            try:
                parsed, raw_problem = validate(text)
                problem = _as_problem(raw_problem)
            except Exception as e:
                raise fail(CallStatus.INVALID_OUTPUT, f"validator raised {type(e).__name__}", str(e),
                           InvalidOutputError) from e
        if problem is not None:
            parsed = None
            record.status, record.error = CallStatus.INVALID_OUTPUT, self._error_text(problem.summary, problem.detail)
        self._log(record, call_id_sink, _attempt_ids)
        return ChatResult(call_id=record.call_id, text=text, latency_ms=record.latency_ms, usage=record.usage,
                          finish_reason=record.finish_reason, data_policy=policy, parsed=parsed, error=problem)

    async def structured(self, provider: str | ProviderRef, messages: Messages, *, validate: Validator,
                         schema: dict, schema_name: str, inputs: list | tuple = (),
                         data_policy: DataPolicy | None = None, params: dict[str, Any] | None = None,
                         retries: int = 1, call_id_sink: list[str] | None = None) -> StructuredResult:
        """JSON reply checked by `validate`. On an invalid reply, ask again once with the problem shown.

        Every attempt's call id is appended to `call_id_sink` as it is logged (pass a list to recover them
        after a cancellation) and onto any GatewayError raised.
        """
        ids: list[str] = []  # this invocation only; the caller's sink may be shared
        usage = Usage()
        latency = 0.0
        msgs = list(messages)
        last: Problem | None = None
        for attempt in range(1, retries + 2):
            try:
                r = await self.chat(provider, msgs, inputs=inputs, data_policy=data_policy, params=params,
                                    response_format=json_schema_format(schema_name, schema), validate=validate,
                                    attempt=attempt, call_id_sink=call_id_sink, _attempt_ids=ids)
            except GatewayError as e:
                e.call_ids = list(ids)
                raise
            except asyncio.CancelledError as e:
                e.gateway_call_ids = list(ids)  # type: ignore[attr-defined]
                raise
            usage = _add_usage(usage, r.usage)
            latency += r.latency_ms
            if r.error is None:
                return StructuredResult(value=r.parsed, raw=r.text, call_ids=list(ids), latency_ms=latency,
                                        data_policy=r.data_policy, usage=usage)
            last = r.error
            msgs = [*messages, {"role": "assistant", "content": r.text}, {"role": "user", "content": (
                f"That reply does not match the required JSON schema: {last.detail[:MAX_ERROR_CHARS]}\n"
                "Reply again with only the corrected JSON object.")}]
        assert last is not None
        raise InvalidOutputError(f"invalid reply after {len(ids)} attempts: {last.summary}", list(ids),
                                 detail=last.detail)
