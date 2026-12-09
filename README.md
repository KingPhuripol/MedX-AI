# medx-contracts

The shared contract for the MedX Case Graph project. It covers three schedule tasks:

- **Sem1 R52**: data types and node types (Pydantic).
- **Sem1 R53**: the API contract between the Dashboard, the Voice Agent and the Backend (OpenAPI).
- **Sem1 R24**: what the project's model sees and must reply with ([docs/R24-target-behaviours.md](docs/R24-target-behaviours.md)).

Status: **v1.14.0**. The backend supports managed encounters with staff work items and actions, [TMT matching, home medication review, FEST and DDInter screening, and staff-recorded allergies](docs/tmt-reconciliation.md). The staff dashboard is in [frontend/](frontend/README.md). It includes pharmacist dispense and handover after a signed review. The CXR Reader can run on an image-capable own model (MedGemma 2 E4B, not yet served on the GPU server), and the [evaluation runner](evaluation/README.md) compares the Case Graph with a Single-Prompt baseline. The CXR path and the evaluation runner have not yet run against a live model.
- Adding an optional field, type or endpoint is a minor version (1.1.0).
- Renaming or removing anything, or making a field required, is a major version (2.0.0) and needs the team to agree first.
- Every change goes in [CHANGELOG.md](CHANGELOG.md).

The decisions in DESIGN.md have a "Check with" owner. Each owner should still look at their decision. If one changes, the change follows the rule above.

The source of truth is `ReportProposal/docs/03`–`07` (proposal v9.6, Table 3.1). **[DESIGN.md](DESIGN.md)** explains how the pieces fit and lists the decisions (C1–C12) made where the proposal leaves a gap. Start there.

The libraries for the backend, frontend and Case Graph runtime, and the repo layout, are in **[docs/decisions/stack.md](docs/decisions/stack.md)**.

The [before-and-after model benchmark](benchmarks/standard-v1/README.md) defines the frozen evaluation cohorts, scoring protocols and rebuild commands for the selected Qwen backbone.

## Use it

```bash
uv sync                                   # Python 3.12+
uv run pytest -q                          # 81 tests
uv run python scripts/export_schemas.py   # regenerate schemas/
```

## Dev environment

```bash
uv run scripts/fetch_pharma_data.py   # TMT 2026, FEST and DDInter into data/pharma (once; not in git)
docker compose up --build             # Postgres 16, SeaweedFS (S3), backend
```

- Pharmacy reference data: the first command downloads the TMTRF20261116 catalogue, the FEST and DDInter indexes and their sources from the team Drive with gdown and checks every SHA-256 ([TMT reconciliation](docs/tmt-reconciliation.md#get-the-reference-data)). Without it the backend falls back to the small synthetic dictionary.

- Backend: http://localhost:8000/docs. `GET /health/ready` says whether Postgres and storage answer.
- Follow a synthetic visit through staff actions, API calls, events and model work in the [Clinical Front Door walkthrough](docs/clinical-front-door-walkthrough.md).
- How to call the API, and what maps to what (endpoints, roles, tables, tasks): [docs/api/](docs/api/README.md).
- On startup the backend migrates the database and adds the demo data if it's missing (`python -m medx_backend.seed`, dev only):
  - users `nurse-demo`, `doctor-demo`, `pharmacist-demo` and `admin-demo`, password `medx-demo`;
  - the synthetic patient `p-demo-001` with its items, and the T1 graph waiting at the nurse checkpoint.
- What works: login, patients, data items, file upload and download, the queue, reading graphs and Snapshots, checkpoint decisions, live events and voice sessions (join tokens and the C7 lifecycle). A new item compiles and runs its stage graph in the background (the Case Graph runtime, `backend/src/medx_backend/runtime/`), up to the Human Checkpoint. Regenerate builds experiment graphs.
- Voice sessions (S1-R33, S2-R46): without `MEDX_LIVEKIT_URL`, `MEDX_LIVEKIT_API_KEY` and `MEDX_LIVEKIT_API_SECRET` the backend hands out fake dev tokens (dev only). The Voice Agent worker moves a session along with `POST /internal/voice/sessions/{id}/status`, and admins read the usage log at `GET /internal/voice/usage`. Both are left out of the contract on purpose; see `backend/src/medx_backend/api/voice.py`.
- Files (S1-R60): `GET /patients/{id}/files/{sha256}` streams the bytes through the backend (no presigned URLs), with an ETag for caching. Uploads accept PNG, JPEG, DICOM, NIfTI (`.nii.gz`), audio and `application/octet-stream`; other types get 415.
- Live events (S1-R63): `GET /events` is a Server-Sent Events stream. It needs the staff token in the `Authorization` header (browser `EventSource` can't send it; the staff dashboard uses `EventSource` on its same-origin proxy, which adds the header from its session cookie). Resume with `Last-Event-ID`. Try it:
  ```bash
  TOKEN=$(curl -s localhost:8000/auth/login -H 'content-type: application/json' \
    -d '{"username":"nurse-demo","password":"medx-demo"}' | jq -r .access_token)
  curl -N localhost:8000/events -H "Authorization: Bearer $TOKEN"   # then post an item from another shell
  ```
- The runtime: compile jobs are saved with the item (`runtime/jobs.py`), `compile_trigger.py` only wakes the runner (`runtime/runner.py`), `runtime/runstore.py` is the Postgres RunStore, and `runtime/gateway.py` connects the Model Gateway (call log in `gateway_calls`, S3 images). `MEDX_RUNTIME_ENABLED=false` turns it off.
- Auth (S1-R61):
  - every endpoint except `/health*` and `/auth/login` needs a bearer token;
  - who may do what is one table, `backend/src/medx_backend/permissions.py`;
  - staff log in for a JWT (issuer `medx-backend`, audience `medx-dashboard`);
  - the Voice Agent and the Case Graph Compiler/Executor use service tokens (`mxs_...`) with scopes, not staff logins. A service token never works on a staff endpoint, and a staff token never works as a service.
- Users and service accounts are managed with a CLI, not over HTTP. The token is printed once; only its sha256 is stored:
  ```bash
  docker compose exec backend python -m medx_backend.admin create-service --name voice-1 --kind voice_agent
  docker compose exec backend python -m medx_backend.admin list   # also create-user, set-password, deactivate-user, deactivate-service
  ```
- S3 storage: http://localhost:8333 (access key `medx`, secret `medx-dev-secret`, dev only). Browse it with any S3 client, e.g. `aws --endpoint-url http://localhost:8333 s3 ls s3://medx-files`.
- Ports, users and passwords can be changed in `.env` (copy `.env.example`).
- Edits under `backend/src` reload on their own.
- Logs (S1-R57): one access line per request on stdout (route template, status, time, caller; never bodies, query strings or tokens), plain text in dev and JSON elsewhere. Every response has an `X-Request-ID`; a valid incoming one is kept. Read them with `docker compose logs backend`.
- Audit log (S2-R45): admins read it at `GET /internal/audit` (filters `patient_id`, `actor`, `action`, `since`, `until`; newest first, pages via `before`). Internal, like the voice worker endpoints. Replay is part of the Case Graph core (S1-R68).
- Security (S2-R48): security headers on every response, 429 after 5 failed logins per username and IP in 5 minutes, and `/docs` off outside dev. What is and isn't done for PDPA, and the checklist before any real hospital data, is in [docs/security.md](docs/security.md).
- Staging (S1-R57): `docker-compose.staging.yml` runs the same stack with real secrets, JSON logs and no demo data; see [docs/staging.md](docs/staging.md).
- Backend tests: `cd backend && uv run pytest -q`. Tests that need Postgres and S3 use their own database (`medx_test`) and bucket, and are skipped when the services aren't running (`docker compose up -d --wait postgres s3`).

Model Gateway PoC (`gateway/`): `cd gateway && uv run python -m medx_gateway.demo` sends the demo patient's T1 department task to both team vLLM models and validates the replies with the contract. It needs the `MEDX_GATEWAY_*` settings in `.env` (see `.env.example` and `gateway/README.md`).

For a Python service (Backend, Case Graph, Gateway), install it from this folder with `uv add ../medx` or `pip install -e ../medx[api]`.

The Next.js frontend generates its TypeScript types from the spec into `frontend/src/lib/schema.d.ts`:

```bash
cd frontend && npm run generate
```

`schemas/model/` holds the JSON schema of each model reply, for guided decoding and SFT data. `schemas/examples/` holds one synthetic patient journey: the items (intake → vitals → CXR → labs → new orders), valid T1/T2/T3 graphs with their snapshots, the T1 node outputs and the nurse's decision. Use them as mock data.

## What's inside

| Module | Contents |
|---|---|
| `common.py` | `TypeName` (every type that can flow along an edge), `Source`, `DataPolicy`, `MedicationEntry`, `FileRef` |
| `data.py` | Patient data items: `ClinicalText`, `Vitals`, `LabSeries`, `CXRImage`, `CTVolume`, `MRIVolume`, `MedicationList`, `ConfirmedResult` (one `OutputReview` per output shown), plus the `PatientDataItem` union |
| `outputs.py` | Node outputs: `Findings`, `ImageTokens`, `Alerts`, `MedicationIssues`, `CaseSummary`, `DepartmentSuggestion`, `CareSuggestion`, `Abstention`, the `NodeOutput` union, and `check_output()` for the Executor |
| `snapshot.py` | `Snapshot` (items with `available_at` ≤ assessment time) and `build_snapshot()` |
| `nodes.py` | `NodeKind`, `ProviderKind`, `NODE_LIBRARY` (Table 3.1 as data), `produces()` / `accepts()`, and `TASK_REQUIREMENTS` / `missing_for_task()` (when Reasoning abstains) |
| `graph.py` | `CaseGraph`, `GraphNode`, `Edge`, `CacheKey`, `NodeRun`, `check_graph()` (the 4 validation rules from proposal 3.2.2) |
| `model_io.py` | R24: model response schemas, `render_inputs()` (prompt with citable ids), `rule_abstention()`, `to_outputs()`, `gateway_refusal()` (R72 run-time guard), `unsupported_numbers()` (R21 check) |
| `examples.py` | The synthetic T1 → T2 → T3 journey |
| `api.py` | R53 request/response models plus a FastAPI stub (every route returns 501), used only to generate `openapi.json` |

## Rules the types enforce

**Time**
- All timestamps must include a timezone.
- `event_time` can't be later than `available_at`, and a lab's `measured_at` can't be later than its `reported_at`.
- A confirmation can't contain an output produced after the confirmation itself. The output may come from an earlier graph version, because Regenerate reuses cached outputs.
- A Snapshot is defined by patient and time (proposal 3.2.2): it rejects items from another patient, or available after the assessment time (leakage). Items from earlier visits stay in and keep their own `encounter_id`.

**Data policy**
- Items from MIMIC or hospital sources are always `local_only`.
- Synthetic and Voice Agent items default to `external_allowed`.
- CT-RATE and BraTS default to `local_only` (C9). Staff entries and confirmations must state their policy explicitly.
- A confirmation of a `local_only` output must itself be `local_only`. The Backend sets a confirmation's policy from the reviewed outputs, rejections included.
- An output's `data_policy` is set by the Executor from the node's **actual inputs**, never from `cites`. `check_output()` checks this and that every cited id was a real input (C6). The Gateway (R72) checks the policy on every external call.

**Values and wire format**
- Unknown fields, NaN and infinity are rejected.
- Every `FileRef` needs `sha256` (the upload endpoint returns it), and `ImageTokens` need `tensor_sha256`. If the bytes change, the cache key changes.
- The `data_type` / `output_type` tags are listed as required in the published JSON Schema.

**Outputs and caching**
- `ImageTokens` are only produced by the project's own Encoder, are always `local_only`, and can only go into a Reasoning node running the project's own model.
- Reasoning outputs must have non-empty `cites`, and `Abstention` must list what was missing.
- A department reasoning node can't output `CareSuggestion`, and a care reasoning node can't output `DepartmentSuggestion`.
- **Cache key** = node kind + reasoning task + provider kind + provider name + model version + params + input hash. Put prompt, rule-set and preprocessing versions into `params`. Human Checkpoints are never cached. Hashes normalise times to UTC, so the same instant gives the same hash whatever the timezone offset.

**`check_graph()` (graph validation)**
- No external-model node may receive `local_only` data, directly or through upstream nodes (R72 at compile time).
- Edge types match, the graph has no cycles, Red-flag and Human Checkpoint are present, items come from the Snapshot, Providers are allowed, and graph and Snapshot are for the same patient, encounter and time.
- **Wiring:** every node has input and leads to a Human Checkpoint. Red-flag sends Alerts **directly** to **every** Human Checkpoint (C11). Reasoning routes its main result, `CaseSummary` and `Abstention` to a Human Checkpoint. Department suggestions go to a nurse, care suggestions to a doctor, medication issues to a pharmacist.
- Ablation graphs record the removed **node ids** (so one of two X-ray readers can be dropped), and those nodes must be absent. Regenerate and ablation graphs need a parent graph. The Backend checks against the parent that removed nodes were Readers.

**API**
- `POST /patients/{id}/items` takes `NewDataItem`, which excludes `ConfirmedResult`; confirmations only come from `POST /checkpoints/{id}/decision`.
- A checkpoint decision has one review per output shown. `edit` must include the edited output with a new id; `confirm` and `reject` must not (C1).
- Voice sessions report `active` / `extracting` / `completed` / `failed` / `expired`, and can be found again by patient after a reload (C7).
- Regenerate targets node ids, so one of two X-ray readers can be swapped alone.
- `/events` is described as `text/event-stream`.
- `GET /graphs/{id}/snapshot` returns the exact Snapshot a graph was built from, for replay.
- Passwords are never trimmed.

## Codex review (12 Nov 2026)

Codex (gpt-6.1-sol) reviewed v0 and reported 18 findings. The concrete ones are fixed above, with regression tests in `tests/test_contracts.py`.

A recheck reported 7 more. Five are fixed: reused cached outputs can be confirmed, ablation stores node ids, Reasoning results must reach staff, the Snapshot keeps earlier-visit items, and `FileRef.sha256` is required. Three were left as not worth the strictness:
- Requiring a Red-flag → Reasoning edge. Alerts already reach staff directly.
- Making `input_hash` independent of format. Mismatched formats only cause an extra recompute, not a wrong result; the Executor should hash typed models.
- Special-casing graphs where an ablation leaves Red-flag with no input at all.

The six items it left for a team decision (decision granularity, server-owned fields, immutability, required inputs, resolving `cites`, voice lifecycle) are now decided in [DESIGN.md](DESIGN.md) as C1, C5, C12, C2, C6 and C7.

A third round (after the decisions) reported 4 more. Two are fixed: a Reader's `read_types` must match what it actually read (`check_output`), and `CaseSummary` must reach staff. The other two were raised before and are still left as too strict: the Red-flag → Reasoning edge, and ablations that leave Red-flag with no input.

### Backend reviews (17 Nov 2026)

Codex (gpt-6.1-sol) reviewed the backend in chunks: data and API (S1-R58 to R64), auth and service accounts, file download plus live events (R60, R63), and voice sessions with their usage log (R33, S2-R46). The real findings are fixed, with regression tests in `backend/tests/`. Skipped on purpose:
- Closing the S3 response body when a download request is cancelled while the backend is still fetching the object from S3. The body is closed once streaming starts, and an unclosed one is only freed later by garbage collection, so the cost is one pooled S3 connection for a short time.
- Ending a LiveKit call when its voice session expires. LiveKit checks a token only when someone joins, so this was left to the Voice Agent worker. Since 18 Nov 2026 the backend also deletes the room when a session ends (see below).

Codex (gpt-6.2-sol) reviewed the Case Graph runtime wiring on 18 Nov 2026 (`backend/src/medx_backend/runtime/`). Fixed, with tests in `backend/tests/test_runtime.py`: per-patient write lock and item `seq` (Snapshots cut at the trigger's seq), compile jobs claimed in seq order with a persisted claim lease, queue ordering by trigger seq, `edit-` namespace for staff-edit output ids, graph-run retries with backoff, lease fence checks (same graph, expiry right before commit), experiment graphs kept out of events, queue, timeline, confirmations and the cache, a no-op call-log `finish` without a start, and a deadline on `Runtime.stop()`. Skipped on purpose:
- A rolling-upgrade cutover with old API replicas still writing items without the patient lock and `seq`. We run a single instance; a multi-replica deploy must drain old writers before the new version starts.

Codex (gpt-6.2-sol) reviewed what the Voice Agent worker needs from the backend on 18 Nov 2026 (S1-R33). Built, with tests in `backend/tests/test_voice.py`: a stored `data_policy` per session (`external_allowed` only for a synthetic patient with `MEDX_VOICE_EXTERNAL_SPEECH` in dev or staging), a speaker token for the session's creator and subscribe-only observer tokens for everyone else, a `voice_outbox` written in the session's transaction and sent to LiveKit by the runtime's voice loop (CreateDispatch with metadata `{"session_id"}` only, ListDispatch before a retry, DeleteRoom on every end), the worker's internal read, claim and generation fence, an atomic finalize that saves the ClinicalText and completes the session in one transaction (the generic item endpoint now refuses `voice_agent` items), and an `extracting` deadline with a periodic sweep. Not done on purpose:
- Taking over a claimed session. The claim lasts until the session ends; a worker that dies leaves the session to expire or time out (15 minutes or `MEDX_VOICE_EXTRACTING_SECONDS`). A renewable short lease would let a second worker finish the call, but the worker has nothing to resume from.
- An idempotency key for CreateDispatch. LiveKit has none; `ListDispatch` before every retry, keyed on the session id in the metadata, stands in for it.

Codex (gpt-6.2-sol) reviewed the voice join-readiness and queue changes on 25 Nov 2026. Fixed: room cleanup (`DeleteRoom`) keeps retrying after a LiveKit 401/403 (only a dispatch fails at once), the voice worker no longer inherits `MEDX_GATEWAY_REQUIRE_PINNED_REVISION` (it calls its Provider by name, so pinning would refuse every extraction), and the event and live-test docs now match the code and the 23 Nov 2026 acceptance run. Skipped on purpose:
- A timeout for a session whose worker claimed it and then died before joining. This is the claimed-session takeover above: the session waits for its expiry.
- Provenance checks and barge-in scoring in `voice/experiments/openai_livekit/`. Those scripts run only on synthetic fixtures in a loopback lab.

Codex (gpt-6.2-sol) reviewed contract 1.12.0 (NEWS2 and the doctor's diagnosis) on 28 Nov 2026. Fixed: a staff edit of an Alerts output keeps the NEWS2 score the Red-flag Node computed (`backend/tests/test_api.py`), a diagnosis retry that echoes the server-set `recorded_by` is still a retry, the Pydantic minimum is 2.12 (`exclude_if` keeps old hashes), and the gateway and voice lockfiles now name the current contract. Skipped on purpose:
- Rewording `coverage.no_measured_vitals` when a Vitals item has only ACVPU or oxygen. The message says no *measured* vital was checked, which is still true, and changing it would change 0.4 output on Replay.
- Pinning a diagnosis revision to the pharmacy sign-off. The pharmacist sees the diagnosis as live context with a notice when it changed after the prescription; the sign-off still covers only the order IDs and the screening Snapshot.
