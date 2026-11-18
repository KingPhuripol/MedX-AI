"""The Model Gateway: one entry point for every model call.

`dispatch(provider, ctx, inputs)` runs one node through the right adapter:
resolve the Provider (kind, pinned revision, external allowlist) -> capability check (task, input
types, modalities) -> data-policy guard (R72) -> rule abstention (C2) -> load and check images ->
adapter (vllm / external / specialist / rules) -> outputs at least as strict as the inputs.

`chat()` / `structured()` are the language-model primitives the vllm and external adapters use
(OpenAI SDK; vLLM and external APIs are both OpenAI-compatible). Every attempt is recorded through
the injected CallSink: `start` before any request, `finish` after, through one `CallScope` per attempt
(finished exactly once, also on cancellation). Refusals are blocked attempts.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx
import openai
from medx_contracts.common import DataPolicy, stable_hash
from medx_contracts.graph import ProviderRef
from medx_contracts.model_io import RunContext, rule_abstention
from medx_contracts.nodes import ProviderKind, accepts
from medx_contracts.outputs import OutputBase

from .adapters import ADAPTERS, CONFIG_ERRORS, NodeCall, http_transient
from .calllog import (
    MAX_ERROR_CHARS,
    CallAttempt,
    CallLink,
    CallScope,
    CallSink,
    CallStatus,
    FinishReason,
    JsonlCallSink,
    Usage,
    new_call_id,
    normalize_finish_reason,
    now,
    prompt_hash,
    safe_name,
    safe_params,
    text_hash,
)
from .config import GatewaySettings
from .errors import (
    GatewayError,
    GatewayTimeout,
    InputRefusedError,
    InvalidOutputError,
    MalformedResponseError,
    PolicyError,
    ProviderCallError,
    RevisionMismatchError,
    UnknownProviderError,
    UnsupportedError,
)
from .files import Attachment, FileResolver, check_attachments, load_images
from .node_io import PROMPT_VERSION, NodeResult, at_least
from .policy import check_destination, check_policy
from .registry import (
    SAMPLING_KEYS,
    AdapterKind,
    Modality,
    NodeTask,
    ProviderConfig,
    ProviderInfo,
    ProviderNotFound,
    ProviderRegistry,
    base_url_allowed,
    build_registry,
    modality_of,
)
from .validation import Problem, Validator, as_problem, schema_names

__all__ = ["ChatResult", "Gateway", "Problem", "RuleHandler", "StructuredResult", "json_schema_format",
           "schema_names"]

Messages = list[dict[str, Any]]

CHAT_ADAPTERS = frozenset({AdapterKind.VLLM, AdapterKind.EXTERNAL})

RuleHandler = Callable[[RunContext, list], "Sequence[OutputBase] | Awaitable[Sequence[OutputBase]]"]
"""In-process rules: (ctx, inputs) -> outputs. Same NodeResult shape as model adapters; no network."""


@dataclass
class ChatResult:
    call_id: str
    text: str
    latency_ms: float
    usage: Usage | None
    finish_reason: FinishReason | None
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


def _with_images(messages: Messages, attachments: Sequence[Attachment]) -> Messages:
    """Append image parts (OpenAI content parts with data URIs) to the last user message."""
    if not attachments:
        return messages
    msgs = [dict(m) for m in messages]
    idx = max((i for i, m in enumerate(msgs) if m.get("role") == "user"), default=None)
    if idx is None:
        msgs.append({"role": "user", "content": []})
        idx = len(msgs) - 1
    content = msgs[idx].get("content")
    parts = [{"type": "text", "text": content}] if isinstance(content, str) else list(content or [])
    parts += [{"type": "image_url", "image_url": {"url": a.data_uri()}} for a in attachments]
    msgs[idx]["content"] = parts
    return msgs


def config_error(e: BaseException) -> BaseException | None:
    """The configuration error (unsupported URL scheme, invalid URL) behind a transport error, if any."""
    seen: set[int] = set()
    cur: BaseException | None = e
    while cur is not None and id(cur) not in seen:
        if isinstance(cur, CONFIG_ERRORS):
            return cur
        seen.add(id(cur))
        cur = cur.__cause__ or cur.__context__
    return None


def check_messages(messages: Messages) -> None:
    """Callers may send text only. Image (or any non-text) content parts are refused: images go in as checked
    `attachments`, which the Gateway turns into image parts itself."""
    for m in messages:
        if not isinstance(m, dict):
            raise InputRefusedError("each message must be a dict", code="message_invalid")
        content = m.get("content")
        if content is None or isinstance(content, str):
            continue
        if not isinstance(content, list) or not all(
                isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str) for p in content):
            raise InputRefusedError("message content parts other than text are refused; pass images as checked "
                                    "attachments", code="raw_content_part_refused")


def _check_max_calls(max_calls: int | None) -> None:
    if max_calls is not None and (isinstance(max_calls, bool) or not isinstance(max_calls, int) or max_calls < 1):
        raise ValueError("max_calls must be None or an int of at least 1")


Identity = dict[str, Any]


def identity(cfg: ProviderConfig) -> Identity:
    return {"provider_name": cfg.name, "provider_kind": cfg.kind, "adapter": str(cfg.adapter) if cfg.adapter else None,
            "model": cfg.model, "revision": cfg.revision}


class Gateway:
    def __init__(self, registry: ProviderRegistry, sink: CallSink, *,
                 http_client: httpx.AsyncClient | None = None, file_resolver: FileResolver | None = None,
                 max_image_bytes: int = 10 * 1024 * 1024, require_pinned: bool = False) -> None:
        self.registry = registry
        self.sink = sink
        if http_client is not None:
            # A redirect could carry the request body past the destination the guard checked, and env proxies
            # (HTTP(S)_PROXY) could route it through a machine we don't control. Refuse such a client.
            if http_client.follow_redirects:
                raise ValueError("http_client must not follow redirects (create it with follow_redirects=False)")
            if http_client.trust_env:
                raise ValueError("http_client must not read proxy settings from the environment "
                                 "(create it with trust_env=False)")
        self._http_client = http_client
        self._own_http: httpx.AsyncClient | None = None
        self.file_resolver = file_resolver
        self.max_image_bytes = max_image_bytes
        self.require_pinned = require_pinned
        self._clients: dict[str, openai.AsyncOpenAI] = {}
        self._limits: dict[str, asyncio.Semaphore] = {}
        self._rules: dict[str, RuleHandler] = {}

    @classmethod
    def from_settings(cls, settings: GatewaySettings | None = None, *, http_client: httpx.AsyncClient | None = None,
                      sink: CallSink | None = None, file_resolver: FileResolver | None = None) -> Gateway:
        s = settings or GatewaySettings()
        return cls(build_registry(s), sink or JsonlCallSink(s.call_log_path), http_client=http_client,
                   file_resolver=file_resolver, max_image_bytes=s.max_image_bytes,
                   require_pinned=s.require_pinned_revision)

    @property
    def call_log(self) -> CallSink:
        """Old name of `sink`."""
        return self.sink

    # ------------------------------------------------------------ providers

    def register_rule(self, name: str, handler: RuleHandler, *, revision: str,
                      tasks_: Iterable[str | NodeTask]) -> ProviderConfig:
        """Register an in-process rules Provider (e.g. rules:redflag) with its handler."""
        cfg = ProviderConfig(name=name, kind=ProviderKind.RULES, revision=revision,
                             tasks=frozenset(NodeTask.parse(t) for t in tasks_))
        self.registry.register(cfg)
        self._rules[name] = handler
        return cfg

    def rule_handler(self, name: str) -> RuleHandler:
        try:
            return self._rules[name]
        except KeyError:
            raise UnsupportedError(f"no rules handler registered for {name!r}", code="no_rule_handler") from None

    def list_providers(self) -> list[ProviderInfo]:
        """Providers with kind, adapter, tasks, modalities and revision (for the Compiler)."""
        return self.registry.list_providers()

    def resolve(self, provider: str | ProviderRef, *, require_pin: bool = False) -> tuple[ProviderConfig, dict[str, Any]]:
        """Registry entry plus the call's own params (from ProviderRef.params).

        Refuses (nothing substituted): an unknown name, a ref whose kind differs from the registry's, a ref
        whose model_version differs from the registry's revision, an unpinned ref or bare name when
        `require_pin`, a ref whose pinned `extra_body` differs from the Provider's, and an external Provider
        whose base URL is not on the allowlist.
        """
        name = provider.name if isinstance(provider, ProviderRef) else provider
        try:
            cfg = self.registry.get(name)
        except ProviderNotFound:
            raise UnknownProviderError(f"no provider named {safe_name(name) or '<invalid name>'!r}") from None
        if isinstance(provider, ProviderRef):
            if provider.kind is not cfg.kind:
                raise GatewayError(f"ProviderRef {provider.name!r} says {provider.kind}, registry says {cfg.kind}",
                                   code="kind_mismatch")
            pinned = provider.model_version
            params = dict(provider.params)
        else:
            pinned, params = None, {}
        if pinned is None and require_pin:
            raise RevisionMismatchError(f"provider {cfg.name!r} is not pinned to a model_version",
                                        code="revision_unpinned")
        if pinned is not None and pinned != cfg.revision:
            raise RevisionMismatchError(f"ProviderRef {cfg.name!r} pins model_version "
                                        f"{safe_name(pinned) or '<invalid>'!r}, registry serves {cfg.revision!r}")
        if "extra_body" in params and params["extra_body"] != cfg.extra_body:
            raise RevisionMismatchError(f"ProviderRef {cfg.name!r} pins an extra_body that differs from the "
                                        "Provider's current one", code="extra_body_mismatch")
        if cfg.kind is ProviderKind.EXTERNAL_MODEL and not base_url_allowed(cfg.base_url,
                                                                            self.registry.external_allowlist):
            raise PolicyError(f"provider {cfg.name!r}: base URL is not on the external allowlist",
                              code="external_not_allowlisted")
        return cfg, params

    def _identity_of(self, provider: str | ProviderRef) -> Identity:
        """Provider identity for the record, also for a name the registry doesn't know."""
        name = provider.name if isinstance(provider, ProviderRef) else provider
        if isinstance(name, str) and name in self.registry:
            return identity(self.registry.get(name))
        return {"provider_name": safe_name(name) or "<invalid name>", "adapter": None, "model": None, "revision": None,
                "provider_kind": provider.kind if isinstance(provider, ProviderRef) else None}

    def check_destination(self, cfg: ProviderConfig, policy: DataPolicy) -> None:
        """local_only data goes only to a network Provider on the local-only allowlist (rules are exempt)."""
        check_destination(cfg.kind, cfg.base_url, policy, self.registry.local_only_allowlist)

    def _client(self, cfg: ProviderConfig) -> openai.AsyncOpenAI:
        if cfg.name not in self._clients:
            self._clients[cfg.name] = openai.AsyncOpenAI(
                api_key=cfg.api_key.get_secret_value() if cfg.api_key else "EMPTY",
                base_url=cfg.base_url,
                timeout=cfg.timeout_s,
                max_retries=0,  # retries are the Gateway's / Executor's decision, and each one is logged
                default_headers=cfg.headers or None,
                http_client=self._http_client or openai.DefaultAsyncHttpxClient(follow_redirects=False,
                                                                                trust_env=False),
            )
        return self._clients[cfg.name]

    def http(self) -> httpx.AsyncClient:
        """Plain HTTP client for non-OpenAI adapters (specialist). Never follows redirects or env proxies."""
        if self._http_client is not None:
            return self._http_client
        if self._own_http is None:
            self._own_http = httpx.AsyncClient(follow_redirects=False, trust_env=False)
        return self._own_http

    def limit(self, cfg: ProviderConfig) -> asyncio.Semaphore:
        if cfg.name not in self._limits:
            self._limits[cfg.name] = asyncio.Semaphore(cfg.max_concurrency)
        return self._limits[cfg.name]

    async def aclose(self) -> None:
        for c in self._clients.values():
            await c.close()
        self._clients.clear()
        if self._own_http is not None:
            await self._own_http.aclose()
            self._own_http = None

    # ------------------------------------------------------------ call log

    def scope(self, provider: ProviderConfig | Identity, *, link: CallLink | None, inputs: Sequence = (),
              pinned: str | None = None, policy: DataPolicy | None = None, attempt: int = 1,
              params: dict[str, Any] | None = None, prompt_revision: str | None = None,
              prompt_sha256: str | None = None, attachments: Sequence[Attachment] = (),
              egress: bool = True, sinks: Iterable[list[str] | None] = ()) -> CallScope:
        """One attempt's record, as an `async with` scope (see CallScope). `params` are filtered by safe_params()
        and `prompt_revision` by safe_name(), so caller text never lands in the record."""
        ident = identity(provider) if isinstance(provider, ProviderConfig) else provider
        link = link or CallLink()
        record = CallAttempt(
            call_id=new_call_id(), started_at=now(), graph_id=link.graph_id, node_id=link.node_id,
            node_run_id=link.node_run_id, voice_session_id=link.voice_session_id, **ident, pinned_revision=safe_name(pinned),
            prompt_revision=safe_name(prompt_revision), params=safe_params(params), data_policy=policy,
            input_ids=[i for x in inputs if (i := getattr(x, "item_id", None) or getattr(x, "output_id", None))],
            attachment_sha256=[a.sha256 for a in attachments], attempt=attempt, prompt_sha256=prompt_sha256,
            egress=egress,
        )
        return CallScope(self.sink, record, sinks)

    async def _blocked(self, provider: ProviderConfig | Identity, err: GatewayError, *, link: CallLink | None,
                       inputs: Sequence, pinned: str | None, sinks: Iterable[list[str] | None] = (),
                       **kw: Any) -> GatewayError:
        """Record a refusal as a blocked attempt (no egress) and return the error to raise."""
        async with self.scope(provider, link=link, inputs=inputs, pinned=pinned, egress=False, sinks=sinks,
                              **kw) as att:
            att.done(CallStatus.REFUSED, error=str(err), error_code=err.code)
        err.call_ids.append(att.call_id)
        return err

    # ------------------------------------------------------------ node dispatch (ModelPort)

    async def dispatch(self, provider: str | ProviderRef, ctx: RunContext, inputs: Sequence, *,
                       link: CallLink | None = None, call_id_sink: list[str] | None = None,
                       max_calls: int | None = None) -> NodeResult:
        """Run one node through its Provider's adapter. The one typed entry point for node calls.

        `max_calls` bounds the HTTP calls this dispatch may make, the repair call included: None is the
        default (one call plus one repair = 2), 1 is one call and no repair. After a failure, the caller
        passes the budget that is left (calls used = len(error.call_ids)), so a transient error during the
        repair never buys a fresh repair. Rules Providers make no HTTP calls.

        Raises GatewayError subclasses (each with `call_ids`, `code`, `transient`). Refusals are
        recorded as blocked attempts and nothing is sent. Pass `call_id_sink` to keep call ids if the
        task is cancelled mid-call.
        """
        _check_max_calls(max_calls)
        inputs = list(inputs)
        pinned = provider.model_version if isinstance(provider, ProviderRef) else None
        base = link or CallLink()
        link = base.model_copy(update={"graph_id": ctx.graph_id, "node_id": ctx.node_id})
        ident = self._identity_of(provider)
        try:
            cfg, params = self.resolve(provider, require_pin=self.require_pinned)
            pinned_prompt = params.get("prompt_version")
            if cfg.adapter in CHAT_ADAPTERS and pinned_prompt is not None and pinned_prompt != PROMPT_VERSION:
                raise RevisionMismatchError(f"ProviderRef {cfg.name!r} pins prompt_version "
                                            f"{safe_name(pinned_prompt) or '<invalid>'!r}, the Gateway runs "
                                            f"{PROMPT_VERSION!r}", code="prompt_revision_mismatch")
            self._check_capability(cfg, ctx, inputs)
            policy = check_policy(cfg.kind, inputs)
            self.check_destination(cfg, policy)
        except GatewayError as e:
            raise await self._blocked(ident, e, link=link, inputs=inputs, pinned=pinned, sinks=[call_id_sink]) from None

        info = {"provider_name": cfg.name, "provider_kind": cfg.kind, "revision": cfg.revision, "data_policy": policy}
        abstention = rule_abstention(ctx, inputs)
        if abstention is not None:  # required data missing: no Provider is called (C2)
            return NodeResult(outputs=at_least([abstention], policy), problems=[], abstained_by_rule=True, **info)

        try:
            attachments = await load_images(inputs, self.file_resolver, max_bytes=self.max_image_bytes)
        except GatewayError as e:
            raise await self._blocked(cfg, e, link=link, inputs=inputs, pinned=pinned, policy=policy,
                                      sinks=[call_id_sink]) from None

        call = NodeCall(provider=provider, config=cfg, params=params, pinned=pinned, ctx=ctx, inputs=inputs,
                        policy=policy, attachments=attachments, link=link, call_id_sink=call_id_sink,
                        max_calls=max_calls)
        result = await ADAPTERS[cfg.adapter].run(self, call)
        result.outputs = at_least(result.outputs, policy)
        for k, v in info.items():
            setattr(result, k, v)
        return result

    def _check_capability(self, cfg: ProviderConfig, ctx: RunContext, inputs: list) -> None:
        types = [getattr(x, "data_type", None) or getattr(x, "output_type", None) for x in inputs]
        modalities = {modality_of(t) for t in types}
        if Modality.VOLUME_3D in modalities:  # unsupported for every Provider, so say so first
            raise UnsupportedError("3D volumes are not supported yet", code="volume_3d_unsupported")
        if Modality.IMAGE_TOKENS in modalities:
            raise UnsupportedError("ImageTokens inputs are not supported yet", code="image_tokens_unsupported")
        wanted = NodeTask(kind=ctx.kind, task=ctx.task)
        if wanted not in cfg.tasks:
            raise UnsupportedError(f"provider {cfg.name!r} does not serve {wanted}", code="task_unsupported")
        allowed = accepts(ctx.kind, cfg.kind)
        bad = sorted({str(t) for t in types if t not in allowed})
        if bad:
            raise UnsupportedError(f"{ctx.kind} with {cfg.kind} does not accept {bad}", code="input_type_unsupported")
        missing = modalities - cfg.modalities
        if missing:
            raise UnsupportedError(f"provider {cfg.name!r} does not take {sorted(missing)} inputs",
                                   code="modality_unsupported")
        if cfg.adapter is AdapterKind.RULES and cfg.name not in self._rules:
            raise UnsupportedError(f"no rules handler registered for {cfg.name!r}", code="no_rule_handler")
        patients = {x.patient_id for x in inputs if getattr(x, "patient_id", None)}
        if len(patients) > 1:
            raise InputRefusedError("inputs belong to more than one patient", code="mixed_patients")

    # ------------------------------------------------------------ language-model calls

    async def chat(self, provider: str | ProviderRef, messages: Messages, *, inputs: list | tuple = (),
                   data_policy: DataPolicy | None = None, response_format: dict | None = None,
                   params: dict[str, Any] | None = None, validate: Validator | None = None,
                   attempt: int = 1, call_id_sink: list[str] | None = None,
                   attachments: Sequence[Attachment] = (), link: CallLink | None = None,
                   prompt_revision: str | None = None, _attempt_ids: list[str] | None = None) -> ChatResult:
        """One logged language-model call. Raises GatewayError subclasses; every outcome is recorded.

        `inputs` are the contract items / outputs the prompt was built from (their policies decide
        where the prompt may go). Free text with no inputs must declare `data_policy`, or it is
        treated as local_only. Messages may hold text only; images go in `attachments`, each of which
        must be a CXR image among `inputs` and is re-checked here (size, sha256 against its FileRef,
        magic bytes, content type). Each call id is appended to `call_id_sink` as soon as its start is
        attempted, so the caller keeps it even if this task is cancelled.
        """
        pinned = provider.model_version if isinstance(provider, ProviderRef) else None
        sinks = [call_id_sink, _attempt_ids]
        ident = self._identity_of(provider)
        try:
            cfg, ref_params = self.resolve(provider, require_pin=self.require_pinned)
            ident = identity(cfg)
            if not cfg.is_llm:
                raise UnsupportedError(f"provider {cfg.name!r} is {cfg.kind}; it runs in-process or through its "
                                       "own adapter, not through chat()", code="not_a_language_model")
            check_messages(messages)
            asked_prompt = prompt_revision or (params or {}).get("prompt_version")
            pinned_prompt = ref_params.get("prompt_version")
            if pinned_prompt is not None and asked_prompt is not None and asked_prompt != pinned_prompt:
                raise RevisionMismatchError(f"ProviderRef {cfg.name!r} pins prompt_version "
                                            f"{safe_name(pinned_prompt) or '<invalid>'!r}, the call uses "
                                            f"{safe_name(asked_prompt) or '<invalid>'!r}", code="prompt_revision_mismatch")
            if attachments and Modality.IMAGE_2D not in cfg.modalities:
                raise UnsupportedError(f"provider {cfg.name!r} does not take images", code="modality_unsupported")
            attachments = check_attachments(attachments, inputs, max_bytes=self.max_image_bytes)
        except GatewayError as e:
            raise await self._blocked(ident, e, link=link, inputs=inputs, pinned=pinned, sinks=sinks,
                                      attempt=attempt) from None

        call_params = {**cfg.params, **ref_params, **(params or {})}
        prompt_revision = prompt_revision or call_params.get("prompt_version")
        sampling = {k: v for k, v in call_params.items() if k in SAMPLING_KEYS}
        log_params = dict(call_params)
        if response_format:
            log_params["response_format"] = response_format.get("type")
            if "json_schema" in response_format:
                js = response_format["json_schema"]
                log_params["response_schema"] = js.get("name")
                log_params["response_schema_sha256"] = stable_hash(js.get("schema"))
        log_params["extra_body"] = cfg.extra_body
        common = {"link": link, "inputs": inputs, "pinned": pinned, "attempt": attempt, "params": log_params,
                  "prompt_revision": prompt_revision, "prompt_sha256": prompt_hash(messages),
                  "attachments": attachments, "sinks": sinks}

        try:
            policy = check_policy(cfg.kind, list(inputs), data_policy)
            self.check_destination(cfg, policy)
        except PolicyError as e:
            raise await self._blocked(cfg, e, **common) from None

        kwargs: dict[str, Any] = {"model": cfg.model, "messages": _with_images(messages, attachments), **sampling}
        if response_format:
            kwargs["response_format"] = response_format
        if cfg.extra_body:
            kwargs["extra_body"] = cfg.extra_body

        async with self.scope(cfg, policy=policy, **common) as att:
            async with self.limit(cfg):
                att.sent()
                try:
                    resp = await self._client(cfg).chat.completions.create(**kwargs)
                except openai.APITimeoutError:
                    raise att.fail(CallStatus.TIMEOUT, f"no answer within {cfg.timeout_s}s", "timeout",
                                   GatewayTimeout) from None
                except openai.APIStatusError as e:
                    code = e.status_code
                    if 300 <= code < 400:
                        raise att.fail(CallStatus.ERROR, f"HTTP {code} (redirect refused)", "redirect_refused",
                                       ProviderCallError, str(e), False) from None
                    raise att.fail(CallStatus.ERROR, f"HTTP {code}", f"http_{code}", ProviderCallError, str(e),
                                   http_transient(code)) from None
                except openai.APIError as e:  # connection errors and other SDK errors
                    if (bad := config_error(e)) is not None:
                        raise att.fail(CallStatus.ERROR, f"configuration error: {type(bad).__name__}",
                                       "config_error", ProviderCallError, str(bad), False) from None
                    raise att.fail(CallStatus.ERROR, type(e).__name__, "connection_error", ProviderCallError, str(e),
                                   True) from None
                except Exception as e:  # e.g. JSONDecodeError while the SDK parses a broken 200 body
                    raise att.fail(CallStatus.INVALID_OUTPUT, f"malformed response: {type(e).__name__}",
                                   "malformed_response", MalformedResponseError, str(e)) from e
                finally:
                    att.received()

            # A 200 can still be malformed (no choices, null message, non-text content): record it, never raw.
            try:
                choice = resp.choices[0] if resp.choices else None
                message = getattr(choice, "message", None)
                if message is None:
                    why = "no choices" if choice is None else "message is null"
                    raise att.fail(CallStatus.INVALID_OUTPUT, f"malformed response: {why}", "malformed_response",
                                   MalformedResponseError)
                content = getattr(message, "content", None)
                if content is not None and not isinstance(content, str):
                    raise att.fail(CallStatus.INVALID_OUTPUT, "malformed response: content is not text",
                                   "malformed_response", MalformedResponseError)
                text = content or ""
                finish_reason = normalize_finish_reason(getattr(choice, "finish_reason", None))
                usage: Usage | None = None
                u = getattr(resp, "usage", None)
                if u is not None:
                    usage = Usage(prompt_tokens=u.prompt_tokens, completion_tokens=u.completion_tokens,
                                  total_tokens=u.total_tokens)
            except GatewayError:
                raise
            except Exception as e:
                raise att.fail(CallStatus.INVALID_OUTPUT, f"malformed response: {type(e).__name__}",
                               "malformed_response", MalformedResponseError, str(e)) from e

            done = {"usage": usage, "finish_reason": finish_reason, "response_sha256": text_hash(text)}
            parsed, problem = None, None
            if validate is not None:
                try:
                    parsed, raw_problem = validate(text)
                    problem = as_problem(raw_problem)
                except Exception as e:
                    raise att.fail(CallStatus.INVALID_OUTPUT, f"validator raised {type(e).__name__}",
                                   "validator_error", InvalidOutputError, str(e), **done) from e
            if problem is not None:
                parsed = None
                att.done(CallStatus.INVALID_OUTPUT, error=problem.summary, error_code=problem.code, **done)
            else:
                att.done(CallStatus.OK, **done)
        return ChatResult(call_id=att.call_id, text=text, latency_ms=att.latency or 0.0, usage=usage,
                          finish_reason=finish_reason, data_policy=policy, parsed=parsed, error=problem)

    async def structured(self, provider: str | ProviderRef, messages: Messages, *, validate: Validator,
                         schema: dict, schema_name: str, inputs: list | tuple = (),
                         data_policy: DataPolicy | None = None, params: dict[str, Any] | None = None,
                         retries: int = 1, max_calls: int | None = None, call_id_sink: list[str] | None = None,
                         attachments: Sequence[Attachment] = (), link: CallLink | None = None,
                         prompt_revision: str | None = None) -> StructuredResult:
        """JSON reply checked by `validate`. On an invalid reply, ask again with the problem shown.

        At most `retries + 1` calls, and never more than `max_calls` when it is given (1 = no repair).
        Every attempt's call id is appended to `call_id_sink` as it starts (pass a list to recover them
        after a cancellation) and onto any GatewayError raised.
        """
        _check_max_calls(max_calls)
        if isinstance(retries, bool) or not isinstance(retries, int) or retries < 0:
            raise ValueError("retries must be an int of at least 0")
        budget = retries + 1 if max_calls is None else min(retries + 1, max_calls)
        ids: list[str] = []  # this invocation only; the caller's sink may be shared
        usage = Usage()
        latency = 0.0
        msgs = list(messages)
        last: Problem | None = None
        for attempt in range(1, budget + 1):
            try:
                r = await self.chat(provider, msgs, inputs=inputs, data_policy=data_policy, params=params,
                                    response_format=json_schema_format(schema_name, schema), validate=validate,
                                    attempt=attempt, call_id_sink=call_id_sink, attachments=attachments, link=link,
                                    prompt_revision=prompt_revision, _attempt_ids=ids)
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
                                 detail=last.detail, code=last.code)
