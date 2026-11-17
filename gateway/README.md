# MedX Model Gateway (proof of concept)

The Model Gateway is the one place every model call goes through. It decides which Provider gets the call, refuses calls that would send `local_only` data to an external Provider, sends the request through the OpenAI Python SDK (vLLM and external APIs are both OpenAI-compatible), checks the reply against the fixed model I/O schemas, and logs every call.

**Status: proof of concept, written 17 Nov 2026.** It is a starting point for Notion tasks S1-R70 (fixed I/O schema + log every model call), S1-R71 (Provider adapters) and S1-R72 (data policy). **Nui owns those tasks** and decides what to keep. The design follows [docs/decisions/stack.md](../docs/decisions/stack.md) (Model Gateway row, sections 2–3), [DESIGN.md](../DESIGN.md) C6/C9 and [docs/R24-target-behaviours.md](../docs/R24-target-behaviours.md).

## What it does

| Part | File | What it does |
|---|---|---|
| Settings | `config.py` | Reads `MEDX_GATEWAY_*` from the environment, the repo-root `.env` and `./.env`. API keys are `SecretStr`, so they never appear in a repr or log |
| Provider registry (R71) | `registry.py` | Maps a `ProviderRef.name` to its kind, base URL, key, model id and default params. Built from settings: `qwen3.5-9b` and `gemma-4-12b` (both `own_model`, on the team's vLLM server), an optional `external_model`, and `rules:*` entries |
| Data-policy guard (R72) | `policy.py` | Before any request: takes the most restrictive policy of the inputs and refuses (`PolicyError`) to send `local_only` data to an `external_model`. Uses the contract's `gateway_refusal()`. Fails safe: a request with no inputs and no declared policy counts as `local_only` |
| Call log (R70) | `calllog.py` | One JSONL record per call, success or failure (see below). Returns the call id for `NodeRun.gateway_call_ids` |
| Gateway | `gateway.py` | `chat()` = one logged call. `structured()` = JSON reply via `response_format` (guided decoding on vLLM), validated, with one retry that shows the model its error |
| Node runner (R24) | `tasks.py` | `run_node()`: `rule_abstention` → prompt (`render_inputs` + response schema) → guided JSON → `parse_response` → `to_outputs` + `check_output`. Works for every language-model node kind in `model_io.py` |
| Demo | `demo.py` | Runs the T1 department suggestion on the synthetic demo patient through every own-model Provider |

Two things the Gateway enforces on its own side:
- **The registry decides the Provider kind.** A `ProviderRef` that claims `own_model` for a name the registry lists as `external_model` is rejected, so a mislabelled ref can't get past the guard.
- **Rules Providers never go over HTTP.** `rules:*` names resolve, but `chat()` refuses them. The rule engines (Red-flag, vitals, pharma) aren't part of this PoC.

### Guided decoding schema

`structured()` sends a **stricter** copy of the contract's `response_schema()` (`tasks.decoding_schema()`). Every reply it allows is still a valid contract response, and replies are still validated with the contract types. It adds:
- `status` is required and comes first, so the model picks "answer" or "abstain" explicitly;
- `cites` is required, may only contain ids that were in the prompt (B2), and must be non-empty for Reasoning (CaseSummary needs cites);
- `cites` comes last, after the answer.

Why: on 17 Nov 2026, with the plain `response_schema()`, both models at temperature 0 sent `"cites": []` (so `to_outputs` failed), and Qwen once left out `status`, which `parse_response()` needs as the union tag. With the stricter schema both answer on the first attempt.

### Retries and timeouts

- An invalid reply (bad JSON, wrong shape, or outputs that fail `check_output`) is retried **once**, with the error shown to the model. Each attempt is its own log record.
- Timeouts and HTTP errors are logged and raised (`GatewayTimeout`, `ProviderCallError`). They are not retried here: stack.md puts "a timeout plus one retry per node" in the Executor. The SDK's own retries are off so every request is logged.
- Every error carries `call_ids`, so a failed `NodeRun` still records its calls.
- If the awaiting task is cancelled (e.g. an Executor timeout), the attempt is logged as `cancelled` and `CancelledError` is re-raised with `gateway_call_ids` on it. Because `asyncio.wait_for` replaces that error with `TimeoutError`, pass `call_id_sink=[]` to `run_node()` / `structured()` / `chat()`: each id is appended as soon as it is logged. A sink may be shared by concurrent calls; each result still reports only its own ids.
- A 200 with a body the SDK can't parse, no choices or a null message raises `MalformedResponseError`; a validator that throws raises `InvalidOutputError`. Both are logged first.
- One `asyncio.Semaphore` per Provider limits parallel calls (`MEDX_GATEWAY_MAX_CONCURRENCY`).
- Redirects are never followed (the Gateway turns `follow_redirects` off, also on an injected `http_client`). A 3xx is logged and raised as `ProviderCallError` "redirect refused", so a request can't end up at a host the guard didn't check.

### Output policy

`run_node()` sets every stored output's `data_policy` to at least the policy the guard used for the call (`StructuredResult.data_policy`). So an input with a missing policy, which the guard treats as `local_only`, can never produce an `external_allowed` output. A rule Abstention gets the same treatment.

### Call log record

`var/calls.jsonl` (git-ignored), one JSON object per line:

`call_id`, `time` (UTC), `provider_name`, `provider_kind`, `model`, `params` (sampling params, `prompt_version`, `response_schema` name and sha256, `extra_body`), `data_policy`, `input_ids` (ids only), `attempt`, `prompt_sha256` (`stable_hash` of the messages), `response_sha256`, `latency_ms`, `usage` (prompt / completion / total tokens), `finish_reason`, `status` (`ok`, `invalid_output`, `timeout`, `error`, `refused`, `cancelled`), `error`.

Prompt and response **text** are stored only when `MEDX_GATEWAY_LOG_PROMPTS=1` (local debugging). Keep it off for anything with MIMIC or hospital data.

The `error` field follows the same rule. With the flag off it holds only safe text: the HTTP status, the exception type, pydantic error types and locations (`validation: string_type@ok.summary`; a location part that is not a name from the response schema, such as a key the model invented, is shown as `<extra>`) or `check_output` codes (`check_output: unknown_cites`). Provider error bodies and rejected values go in only with the flag on. Exceptions do the same: `str(error)` is safe, and `error.detail` keeps the full text for in-process debugging.

## Run it

From `gateway/`:

```bash
uv sync
uvx ruff check .
uv run pytest -q                                      # no network; the HTTP layer is faked with httpx.MockTransport
uv run python -m medx_gateway.demo                    # T1 department suggestion through both own models
MEDX_GATEWAY_LIVE=1 uv run pytest -q tests/test_live.py   # live smoke test against the vLLM endpoints
```

Use in code:

```python
from medx_gateway import Gateway, run_node

gateway = Gateway.from_settings()
result = await run_node(gateway, node.provider, ctx, inputs)   # node.provider is a ProviderRef
node_run.gateway_call_ids = result.call_ids
```

## Settings

Put these in the repo-root `.env` (git-ignored). Names only; never commit values.

| Variable | Meaning |
|---|---|
| `MEDX_GATEWAY_QWEN_BASE_URL`, `MEDX_GATEWAY_QWEN_API_KEY`, `MEDX_GATEWAY_QWEN_MODEL` | Qwen on the team's vLLM server (`own_model`, name `qwen3.5-9b`) |
| `MEDX_GATEWAY_GEMMA_BASE_URL`, `MEDX_GATEWAY_GEMMA_API_KEY`, `MEDX_GATEWAY_GEMMA_MODEL` | Gemma on the team's vLLM server (`own_model`, name `gemma-4-12b`) |
| `MEDX_GATEWAY_USER_AGENT` | User-Agent header; the proxy in front of vLLM rejects requests without it |
| `MEDX_GATEWAY_EXTERNAL_NAME`, `MEDX_GATEWAY_EXTERNAL_BASE_URL`, `MEDX_GATEWAY_EXTERNAL_API_KEY`, `MEDX_GATEWAY_EXTERNAL_MODEL` | Optional external API (`external_model`). Not configured now. Synthetic / `external_allowed` data only |
| `MEDX_GATEWAY_TIMEOUT_S` | Request timeout in seconds (default 60) |
| `MEDX_GATEWAY_MAX_CONCURRENCY` | Parallel calls per Provider (default 4) |
| `MEDX_GATEWAY_MAX_TOKENS` | Default `max_tokens` (default 1024) |
| `MEDX_GATEWAY_CALL_LOG_PATH` | Call log file (default `gateway/var/calls.jsonl`) |
| `MEDX_GATEWAY_LOG_PROMPTS` | `1` stores prompt and response text in the log. Default off |
| `MEDX_GATEWAY_LIVE` | `1` runs the live smoke test |

Own-model requests send `chat_template_kwargs: {"enable_thinking": false}` (vLLM `extra_body`), temperature 0.

## Deliberately not done

- **Call log in Postgres.** stack.md puts it in a Postgres table; the PoC writes JSONL. `CallRecord` is meant to move there unchanged.
- **Images.** No multimodal requests (`image_items()`), no ImageTokens path to the own model.
- **Rules Providers.** Registered by name only; Red-flag and the rules Readers / Pharma Agent run elsewhere.
- **Executor duties.** No Output Store, `CacheKey`, timeout retry per node or `NodeRun` writing; that is `medx_graph` (Nui).
- **External Provider adapter specifics** (other auth styles, non-OpenAI APIs, image upload). The registry entry and the guard are there; nothing is configured.
- **Department codes.** The prompt asks for a snake_case code (e.g. `emergency`); the department table is still open (DESIGN.md C8, D9).
- **Streaming**, cost tracking, and metrics beyond what the log holds.

## Data rules

Synthetic data only (`medx_contracts.examples`). The PoC only calls the vLLM HTTP endpoints; it does not log into or run anything on the GPU server.
