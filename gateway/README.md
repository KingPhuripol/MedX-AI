# MedX Model Gateway

The Model Gateway is the one place every model call goes through. It resolves which Provider gets the call and checks that it is the pinned revision, refuses calls that would send `local_only` data to an external Provider, runs the call through the right adapter (vLLM, external API, specialist model or in-process rules), checks the reply against the fixed model I/O schemas, and records every attempt through a call sink.

**Status:** the PoC of 17 Nov 2026 turned into the Gateway for Notion tasks S1-R70 (call log), S1-R71 (Provider adapters) and S1-R72 (data policy) on 18 Nov 2026. Nui and Wan own those tasks; this version is **in review**. The design follows [docs/decisions/stack.md](../docs/decisions/stack.md) (Model Gateway row, sections 2–3), [DESIGN.md](../DESIGN.md) C2/C6/C9 and [docs/R24-target-behaviours.md](../docs/R24-target-behaviours.md).

## What it does

| Part | File | What it does |
|---|---|---|
| Settings | `config.py` | Reads `MEDX_GATEWAY_*` from the environment, the repo-root `.env` and `./.env`. API keys are `SecretStr`, so they never appear in a repr or log |
| Provider registry (R71) | `registry.py` | Maps a `ProviderRef.name` to its kind, adapter, **revision**, supported **tasks** and input **modalities**, base URL, key, model id and default params. `list_providers()` is what the Compiler reads |
| Adapters (R71) | `adapters.py` | `vllm` and `external` (OpenAI-compatible chat), `specialist` (HTTP JSON), `rules` (in-process handler). All return the same `NodeResult` |
| Image inputs | `files.py` | `FileResolver` protocol (patient-scoped bytes by `FileRef`) and the checks on CXR images before they are attached |
| Data-policy guard (R72) | `policy.py` | Before any request: takes the most restrictive policy of the inputs and refuses (`PolicyError`) to send `local_only` data to an `external_model`, or to any network Provider whose base URL is not on the local-only allowlist (`check_destination`). Uses the contract's `gateway_refusal()`. Fails safe: a request with no inputs and no declared policy counts as `local_only`, and an empty local-only allowlist refuses all |
| Call sink (R70) | `calllog.py` | `CallSink` protocol plus memory and JSONL sinks. `CallScope` is the one start-to-finish path for every attempt: `start` is persisted before any request; `finish` records the outcome exactly once |
| Gateway | `gateway.py` | `dispatch()` = one node through its adapter. `chat()` = one logged language-model call. `structured()` = JSON reply via `response_format` (guided decoding on vLLM), validated, with one repair attempt |
| Node I/O (R24) | `node_io.py` | Prompt (`render_inputs` + response schema), guided-decoding schema, reply validator, `NodeResult` |
| Node runner | `tasks.py` | `run_node()`, the entry the graph runtime calls; the T1 demo task |
| Demo | `demo.py` | Runs the T1 department suggestion on the synthetic demo patient through every own-model Provider |

## Node dispatch

```python
result = await gateway.dispatch(provider_ref, ctx, inputs, link=CallLink(node_run_id=...), call_id_sink=ids,
                                max_calls=None)
# same as: await run_node(gateway, provider_ref, ctx, inputs, link=..., call_id_sink=ids, max_calls=None)
```

`dispatch()` does, in order (nothing is sent until step 6):
1. **Resolve.** Look up the Provider (an unknown name is refused, `unknown_provider`). Refuse a `ProviderRef` whose `kind` differs from the registry's, whose `model_version` differs from the registry's `revision` (no silent substitution), whose pinned `prompt_version` differs from the Gateway's (`prompt_revision_mismatch`) or whose pinned `extra_body` differs from the Provider's (`extra_body_mismatch`), or that is unpinned (or a bare name) when `MEDX_GATEWAY_REQUIRE_PINNED_REVISION=1`. Refuse an external Provider whose base URL is not on the allowlist.
2. **Capability.** Refuse 3D volumes and ImageTokens inputs (not supported yet), a node kind / task the Provider does not serve, input types the node does not accept for this Provider kind (`accepts()`), input modalities the Provider does not take, and inputs from more than one patient.
3. **Policy.** `check_policy()` over every input (attached images are inputs too), then the destination: `local_only` data goes only to a network Provider whose base URL is on `MEDX_GATEWAY_LOCAL_ONLY_ALLOWLIST` (`local_only_not_allowlisted`). Provider kind is not proof of where a request goes: a `specialist_model` or `own_model` with an outside URL is refused like an external one. In-process rules Providers are exempt.
4. **Rule abstention (C2).** If `rule_abstention()` says required data is missing, return the Abstention. No Provider is called and nothing is logged.
5. **Images.** Load and check every image input through the `FileResolver`.
6. **Adapter.** Run the call.
7. **Output policy.** Every output is at least as strict as the policy of the consumed inputs (`at_least`).

A refusal in steps 1–3 or 5 is recorded as a **blocked attempt** (`status=refused`, `egress=false`, an `error_code`) and raised. Tests assert zero outbound HTTP requests for each refusal. `chat()` and `structured()` run the same identity, pin, policy and destination checks.

**Call budget.** `max_calls` (on `dispatch`, `run_node` and `structured`) bounds the HTTP calls of one dispatch, the repair call included: `None` is the default (one call plus one repair = 2), `1` is one call and no repair. Values below 1 raise `ValueError`. After a failure the caller passes the budget that is left (calls used = `len(error.call_ids)`), so a transient error during the repair never buys a fresh repair: with a budget of 3, an invalid reply then a 503 leaves `max_calls=1`. `structured(retries=n)` makes at most `n + 1` calls, and never more than `max_calls`.

`NodeResult` carries `outputs`, `problems` (and `problem`), `response`, `call_ids`, `latency_ms`, `usage`, `abstained_by_rule`, `abstained`, `provider_name`, `provider_kind`, `revision`, `prompt_revision` and `data_policy`. Failures raise `GatewayError` subclasses; each has `call_ids`, a safe `code` and `transient` (true for timeouts, HTTP 408, 429 and 5xx, connection errors and `file_unavailable`; refusals, unsupported requests, configuration errors such as an unsupported URL scheme (`config_error`) and invalid replies are terminal). An unexpected exception inside an attempt is recorded and raised as `GatewayError` with code `internal_error`.

### Adapters

| Adapter | Provider kind | What it sends |
|---|---|---|
| `vllm` | `own_model` | OpenAI-compatible chat with guided JSON (`response_format`), `chat_template_kwargs: {"enable_thinking": false}` |
| `external` | `external_model` | Same as vLLM, to an allowlisted base URL only. Never `local_only` data. Checked CXR images go in as `image_url` data-URI parts when the Provider takes `image_2d` |
| `specialist` | `specialist_model` | `POST` to its URL: `{"task", "model", "revision", "input_ids", "images": [{"item_id", "content_type", "sha256", "data_base64"}]}`. Reply: a `ReaderResponse` JSON (`status`, `summary`, `findings`, `cites`). Deterministic, so an invalid reply is not repaired |
| `rules` | `rules` | Nothing: an in-process handler `(ctx, inputs) -> outputs` (sync or async), registered with `gateway.register_rule(name, handler, revision=..., tasks_=[...])`. Its outputs are checked like model outputs (allowed types from `produces()`, node ids, `check_output`) and inherit the input policy |

The own model does not serve image Readers yet: `produces(reader_cxr, own_model)` is ImageTokens only, and that path needs verified serving support. The registry refuses such a Provider, and 3D (`reader_ct_mri`) for every Provider.

### Images

`Gateway(file_resolver=...)` takes an object with `async read(patient_id, file: FileRef, *, max_bytes) -> bytes`. The backend's resolver reads S3 and must refuse a file that is not that patient's. It raises `files.FileStorageUnavailable` when the store is down (the Gateway raises `FileUnavailableError`, transient) and `files.FileRefused` for ownership or integrity refusals (`image_refused`, terminal); any other exception is terminal too (`image_unreadable`). The Gateway then checks, for each CXR: format PNG or JPEG (and a matching `content_type` when set), size within `MEDX_GATEWAY_MAX_IMAGE_BYTES` (declared and actual), `sha256` equal to the `FileRef`, and the PNG / JPEG magic bytes. Resolver errors are reported by exception type only. The log stores the image sha256, never the bytes.

The same checks run on every path. `chat()` / `structured()` re-check each caller-supplied `Attachment` against the CXR input it names (size, sha256 against that item's `FileRef`, magic bytes, content type), so an allowed item id can't carry another patient's or altered bytes. Messages may hold text only: a caller's raw `image_url` (or any non-text) content part is refused (`raw_content_part_refused`); the Gateway adds image parts itself from checked attachments.

### Provider identity and listing

```python
for p in gateway.list_providers():          # or registry.list_providers() / list_providers(gateway)
    p.name, p.kind, p.adapter, p.revision, p.tasks, p.modalities, p.deterministic
ref = p.ref({"temperature": 0.0})            # a ProviderRef pinned to p.revision and p.params
```

`p.params` holds the registry's sampling defaults, the prompt revision (`prompt_version`) for chat adapters and the Provider's `extra_body` (e.g. `enable_thinking`) when it has one, so `ref()` pins all of them. A replayed ref whose pinned `prompt_version` or `extra_body` no longer matches what the Gateway would run is refused (`RevisionMismatchError`), never run with the new values.

Tasks are strings such as `reader_text`, `reasoning:department`, `red_flag`. Registration checks each task against the Node Library (`NODE_LIBRARY[kind].providers`). A server that reuses a model alias with new weights needs a new revision from the team; the revision, not the model id, is what a `ProviderRef` pins.

### Abstention: two layers

- **Hard (C2).** If `rule_abstention()` says required data didn't reach the node, the Gateway returns that Abstention and calls no Provider.
- **Soft (R24 B3, `model_io.py` behaviour 3).** When the data arrived but doesn't support an answer, the model may reply `abstain`; it is stored as an Abstention. The guided-decoding schema keeps the abstain branch, and the prompt says to answer when the data is thin but enough (prompt revision `gw-2`).

`allow_abstain=False` on `decoding_schema()`, `build_messages()` and `node_validator()` is a strict option: no abstain branch, and an abstain reply is invalid (`error_code=abstain_not_allowed`) and uses the one repair attempt. It is off by default. (`gw-1`, earlier on 18 Nov 2026, made strict the default; that read C2 too broadly and was reverted.)

### Guided decoding schema

`structured()` sends a **stricter** copy of the contract's `response_schema()` (`node_io.decoding_schema()`). Every reply it allows is still a valid contract response, and replies are still validated with the contract types. It adds:
- `status` is required and comes first;
- `cites` is required, may only contain ids that were in the prompt (B2), and must be non-empty for Reasoning (CaseSummary needs cites);
- `cites` comes last, after the answer;
- no abstain branch, in strict mode only (above).

Why: on 17 Nov 2026, with the plain `response_schema()`, both models at temperature 0 sent `"cites": []` (so `to_outputs` failed), and Qwen once left out `status`, which `parse_response()` needs as the union tag. With the stricter schema both answer on the first attempt.

### Retries and timeouts (review fixes of 17 Nov 2026, kept)

- An invalid reply (bad JSON, wrong shape, a model abstention, or outputs that fail `check_output`) gets **one** repair attempt, with the error shown to the model. Each attempt is its own record.
- Timeouts and HTTP errors are recorded and raised (`GatewayTimeout`, `ProviderCallError`). They are not retried here: the Executor owns the single retry budget. The SDK's own retries are off so every request is recorded.
- Every error carries `call_ids`, so a failed `NodeRun` still records its calls.
- If the awaiting task is cancelled (e.g. an Executor timeout), the attempt is finished as `cancelled` and `CancelledError` is re-raised with `gateway_call_ids` on it. Every `finish` write is shielded and runs to completion even if the caller is cancelled during it; a cancellation that lands after `start()` committed but before it returned still finishes the record. Because `asyncio.wait_for` replaces that error with `TimeoutError`, pass `call_id_sink=[]` to `run_node()` / `dispatch()` / `structured()` / `chat()`: each id is appended as soon as `start()` is called, before it returns. A sink may be shared by concurrent calls; each result still reports only its own ids.
- A 200 with a body the SDK can't parse, no choices, a null message or a `content` that is not text raises `MalformedResponseError`; a validator that throws raises `InvalidOutputError`. Both are recorded first.
- One `asyncio.Semaphore` per Provider limits parallel calls (`MEDX_GATEWAY_MAX_CONCURRENCY`).
- Redirects are never followed and environment proxies (`HTTP(S)_PROXY`) are never used: the Gateway's own clients use `follow_redirects=False, trust_env=False`, and an injected `http_client` that follows redirects or trusts the environment is refused with `ValueError` (create it with `trust_env=False`). The specialist adapter uses the same client. A 3xx is recorded and raised as `ProviderCallError` "redirect refused", so a request can't end up at a host the guard didn't check.
- Allowlist matching (external and local-only) refuses a URL whose path holds dot segments (`..`, `.`, `%2e`) or encoded slashes or backslashes (`%2f`, `%5c`, `\`), and a base URL must be `http` or `https`.

## Call log (R70)

```python
class CallSink(Protocol):
    async def start(self, attempt: CallAttempt) -> None: ...          # durable before any request
    async def finish(self, call_id: str, outcome: CallOutcome) -> None: ...
```

- `start` is awaited before any egress. If it raises, nothing is sent (`CallLogError`). A start without a finish means the outcome is unknown (e.g. the process died mid-call).
- `finish` is called exactly once per attempt, on every route out (`CallScope`). If it fails, `CallLogError` is raised with the call id, except during a cancellation, where the cancellation wins. If `start` fails, `CallLogError` is raised (nothing sent) and a best-effort `finish` (`call_log_failed`) closes the row in case the start did commit.
- Rules attempts and blocked attempts are recorded too, with `egress=false`.
- Sinks here: `MemoryCallSink` (tests) and `JsonlCallSink` (`var/calls.jsonl`, git-ignored; one `start` and one `finish` line per attempt, the `start` line fsynced before `start()` returns; `read()` merges them). `CallLog` is the old name of `JsonlCallSink`. The backend adds the Postgres sink; the protocol has no SQLAlchemy in it.

**Rules for the Postgres `CallSink`** (backend):
- `call_id` is the primary key (unique).
- `start` inserts the row and commits it in its own transaction before it returns; the Gateway sends nothing until then.
- `finish` is a conditional update committed on its own: `UPDATE ... SET status = ..., ... WHERE call_id = :id AND status IS NULL`. It is safe to repeat and a no-op on a row that doesn't exist (a cancelled or failed start may be finished once without one).
- No foreign key to a `NodeRun` that isn't committed yet: link fields (`node_run_id`, `graph_id`, ...) are plain columns, so a start can commit before the Executor's `NodeRun` does.
- The sink uses its own session / connection, never one shared with the Executor, so an Executor rollback can't remove a start that a request already followed.

`CallAttempt` (at start): `call_id`, `started_at`, link fields `graph_id`, `node_id`, `node_run_id`, `voice_session_id`, `provider_name`, `provider_kind` and `adapter` (both null only for a blocked attempt naming an unknown Provider), `model` (effective model id), `revision` (effective revision), `pinned_revision` (what the ref asked for), `prompt_revision`, `params`, `data_policy`, `input_ids`, `attachment_sha256`, `attempt`, `prompt_sha256`, `egress`.

`params` holds only an allowlist (`calllog.safe_params`): numeric sampling params (`temperature`, `top_p`, `max_tokens`, `seed`, `presence_penalty`, `frequency_penalty`), `prompt_version` and `response_schema` as short names, the `response_format` type (`json_schema`, `json_object`, `text` or `other`), `response_schema_sha256`, and `stop_sha256` / `extra_body_sha256`. Any other key, and any value of the wrong shape, is dropped. `pinned_revision` and `prompt_revision` are kept only when they are short plain names.

`CallOutcome` (at finish): `status` (`ok`, `invalid_output`, `timeout`, `error`, `refused`, `cancelled`), `finished_at`, `latency_ms`, `usage` (prompt / completion / total tokens), `finish_reason` (mapped to `stop`, `length`, `content_filter`, `tool_calls` or `other`), `response_sha256`, `error_code`, `error`, `cost_usd` (nullable; nothing is priced yet).

Records never hold prompt or reply text, image bytes, credentials or Provider exception text. `error` holds only safe text: the HTTP status, the exception type, pydantic error types and locations (`validation: string_type@ok.summary`; a location part that is not a name from the response schema, such as a key the model invented, is shown as `<extra>`), `check_output` codes (`check_output: unknown_cites`) or refusal reasons with ids. Exceptions do the same: `str(error)` is safe, and `error.detail` keeps the full text for in-process debugging. **Changed from the PoC:** `MEDX_GATEWAY_LOG_PROMPTS` is gone; no setting puts text into the log.

## Run it

From `gateway/`:

```bash
uv sync
uvx ruff check .
uv run pytest -q                                      # no network; HTTP is faked with httpx.MockTransport
uv run python -m medx_gateway.demo                    # T1 department suggestion through both own models
MEDX_GATEWAY_LIVE=1 uv run pytest -q tests/test_live.py   # live smoke test against the vLLM endpoints
```

Use in code:

```python
from medx_gateway import CallLink, Gateway, run_node

gateway = Gateway.from_settings(sink=postgres_sink, file_resolver=s3_resolver)   # defaults: JSONL sink, no images
gateway.register_rule("rules:redflag", redflag_handler, revision="redflag-0.1", tasks_=["red_flag"])
result = await run_node(gateway, node.provider, ctx, inputs, link=CallLink(node_run_id=run_id))
node_run.gateway_call_ids = result.call_ids
```

## Providers

The model Providers are a list in a JSON file, not code. The default is
`src/medx_gateway/providers.json`; set `MEDX_GATEWAY_PROVIDERS_FILE` to use another. Each entry:

| Field | Meaning |
|---|---|
| `name` | The Provider name graphs pin (e.g. `qwen3.5-9b`) |
| `kind` | `own_model` (team vLLM), `external_model` (allowlisted API, synthetic data only) or `specialist_model` (CXR Findings service) |
| `base_url` | OpenAI-compatible base URL, or the specialist's full URL. Empty: the entry is skipped on this machine |
| `model` | Model id sent in the request: a served model or a LoRA adapter name |
| `revision` | Required when `base_url` is set. Change it whenever the weights, LoRA adapter or served model change, or old cached outputs are reused |
| `api_key_env` | Name of the variable that holds the key. Never put a key in the file |
| `tasks`, `modalities` | Optional. `modalities` is the capability flag: `["text"]` by default, `["text", "image_2d"]` for a model that takes CXR images. Defaults by kind: own models serve the text tasks (plus `reader_cxr` if `modalities` has `image_2d`), external models the external text tasks (plus `reader_cxr` if `modalities` has `image_2d`), specialists `reader_cxr` |
| `params`, `extra_body` | Optional sampling overrides and request fields (e.g. `{"chat_template_kwargs": {"enable_thinking": false}}` for models with a thinking mode) |
| `timeout_s`, `max_concurrency` | Optional per-Provider limits |

**Own model with image input (MedGemma 2 E4B).** An `own_model` entry that lists `image_2d` serves
`reader_cxr`: the Gateway sends the checked image as an image content part (same path as an external
Provider) and builds Findings from the `ReaderResponse`. Its `ProviderInfo.params` carry `image_input: true`,
which `ref()` copies into the `ProviderRef`, so the Compiler plans Findings for it (an own model without image
input still means ImageTokens, which the Gateway refuses until the connector is trained). The default file has
an entry `medgemma-2-e4b` (`MEDX_GATEWAY_MEDGEMMA_*`), skipped when unset. `local_only` images go to it only when
its base URL is on `MEDX_GATEWAY_LOCAL_ONLY_ALLOWLIST`. Serve it with `scripts/serve_medgemma.sh`. CT/MRI stays
refused.

`${VAR}` and `${VAR:-default}` in any string read the environment or `.env`. The default file reads
the variables below, so adding a model (e.g. Gemma 4 31B or our fine-tuned LoRA) is a new entry, not a
code change. A bad file or entry stops the Gateway from starting.

## Settings

Put these in the repo-root `.env` (git-ignored). Names only; never commit values.

| Variable | Meaning |
|---|---|
| `MEDX_GATEWAY_PROVIDERS_FILE` | The providers file (default: the packaged `providers.json`) |
| `MEDX_GATEWAY_QWEN_BASE_URL`, `MEDX_GATEWAY_QWEN_API_KEY`, `MEDX_GATEWAY_QWEN_MODEL`, `MEDX_GATEWAY_QWEN_REVISION` | Read by the default file: Qwen on the team's vLLM server (`own_model`, name `qwen3.5-9b`) |
| `MEDX_GATEWAY_GEMMA_BASE_URL`, `MEDX_GATEWAY_GEMMA_API_KEY`, `MEDX_GATEWAY_GEMMA_MODEL`, `MEDX_GATEWAY_GEMMA_REVISION` | Read by the default file: Gemma on the team's vLLM server (`own_model`, name `gemma-4-12b`) |
| `MEDX_GATEWAY_MEDGEMMA_BASE_URL`, `MEDX_GATEWAY_MEDGEMMA_API_KEY`, `MEDX_GATEWAY_MEDGEMMA_MODEL`, `MEDX_GATEWAY_MEDGEMMA_REVISION` | Read by the default file: MedGemma 2 E4B on the team's vLLM server (`own_model` with image input, name `medgemma-2-e4b`, model `google/medgemma-2-E4B-it`). Add its base URL to the local-only allowlist before sending it `local_only` data |
| `MEDX_GATEWAY_USER_AGENT` | User-Agent header; the proxy in front of vLLM rejects requests without it |
| `MEDX_GATEWAY_EXTERNAL_NAME`, `MEDX_GATEWAY_EXTERNAL_BASE_URL`, `MEDX_GATEWAY_EXTERNAL_API_KEY`, `MEDX_GATEWAY_EXTERNAL_MODEL`, `MEDX_GATEWAY_EXTERNAL_REVISION` | Read by the default file: an optional external API (`external_model`). Synthetic / `external_allowed` data only. For image input, add `"modalities": ["text", "image_2d"]` to its entry |
| `MEDX_GATEWAY_EXTERNAL_ALLOWLIST` | Comma-separated base URLs an external Provider may use (same scheme, host and port; path at or under). Empty: no external Provider can be registered |
| `MEDX_GATEWAY_LOCAL_ONLY_ALLOWLIST` | Comma-separated base URLs of machines the team controls: the vLLM servers (Qwen, Gemma) and the specialist. Same matching as the external allowlist. A network Provider gets `local_only` data only when its base URL matches; empty refuses all (fail closed). Rules Providers are exempt |
| `MEDX_GATEWAY_SPECIALIST_NAME`, `MEDX_GATEWAY_SPECIALIST_URL`, `MEDX_GATEWAY_SPECIALIST_API_KEY`, `MEDX_GATEWAY_SPECIALIST_MODEL`, `MEDX_GATEWAY_SPECIALIST_REVISION` | Optional team-hosted CXR specialist (`specialist_model`, default name `specialist:cxr`, task `reader_cxr`). The URL is the full endpoint |
| `MEDX_GATEWAY_MAX_IMAGE_BYTES` | Largest image the Gateway attaches (default 10 MiB) |
| `MEDX_GATEWAY_REQUIRE_PINNED_REVISION` | `1`: `dispatch()` refuses a `ProviderRef` without `model_version`. Default off |
| `MEDX_GATEWAY_TIMEOUT_S` | Request timeout in seconds (default 60) |
| `MEDX_GATEWAY_MAX_CONCURRENCY` | Parallel calls per Provider (default 4) |
| `MEDX_GATEWAY_MAX_TOKENS` | Default `max_tokens` (default 1024) |
| `MEDX_GATEWAY_CALL_LOG_PATH` | JSONL call log for local development (default `gateway/var/calls.jsonl`) |
| `MEDX_GATEWAY_LIVE` | `1` runs the live smoke test |

`MEDX_GATEWAY_LOG_PROMPTS` and `MEDX_GATEWAY_EXTERNAL_IMAGE_INPUT` are no longer read (the second is an
entry's `modalities` now).

## Deliberately not done

- **Postgres sink.** The backend implements `CallSink`; see "Open points" in the hand-off.
- **ImageTokens and 3D.** The own encoder path and CT / MRI volumes need independently verified serving support. Both are refused.
- **Rule engines.** The Gateway runs rules handlers; the Red-flag, vitals and pharma rules themselves live with the graph runtime and are registered at start-up.
- **Executor duties.** No Output Store, `CacheKey`, node retry or `NodeRun` writing; that is `medx_graph`.
- **Synthetic-provenance check for egress.** External egress is decided by `data_policy`, as the contract defines it. Voice Agent items default to `external_allowed`; deciding voice egress server-side is open.
- **Department codes.** The prompt asks for a snake_case code (e.g. `emergency`); the department table is still open (DESIGN.md C8, D9).
- **Streaming**, pricing (cost stays null) and metrics beyond what the log holds.

## Review notes, 18 Nov 2026

Codex (gpt-6.2-sol) reviewed the Gateway on 18 Nov 2026. Fixed: destination trust for `local_only` (local-only allowlist), attachment and raw image-part checks on `chat()` / `structured()`, `require_pinned` on bare names, one finalization path (`CallScope`) for cancellation and odd 200 replies, prompt / `extra_body` pinning, allowlisted log params and mapped `finish_reason`, the `max_calls` budget, no env proxies and no dot-segment allowlist matches, 408 / file-store / config-error classification, JSONL fsync and the Postgres sink rules, and blocked records for unknown Providers. Skipped on purpose:

- **Full image decoding** (to catch a truncated PNG): the Gateway checks size, sha256 and magic bytes; decoding belongs to the specialist that reads the image.
- **Patient ownership in the FileResolver**: the backend's S3 resolver must check that the file belongs to the patient before reading (wave 2); the Gateway's sha256 check already refuses bytes that are not the `FileRef`'s.
- **Weights swapped behind a vLLM alias without a revision bump**: the revision is the team's assertion about the weights, as documented above; the Gateway can't see the weights.

## Data rules

Synthetic data only (`medx_contracts.examples` and the test fixtures). The Gateway only calls the configured HTTP endpoints; it does not log into or run anything on the GPU server.
