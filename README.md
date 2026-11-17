# medx-contracts

The shared contract for the MedX Case Graph project. It covers three schedule tasks:

- **Sem1 R52**: data types and node types (Pydantic).
- **Sem1 R53**: the API contract between the Dashboard, the Voice Agent and the Backend (OpenAPI).
- **Sem1 R24**: what the project's model sees and must reply with ([docs/R24-target-behaviours.md](docs/R24-target-behaviours.md)).

Status: **v1.0.0, frozen 12 Nov 2026.**
- Adding an optional field, type or endpoint is a minor version (1.1.0).
- Renaming or removing anything, or making a field required, is a major version (2.0.0) and needs the team to agree first.
- Every change goes in [CHANGELOG.md](CHANGELOG.md).

The decisions in DESIGN.md have a "Check with" owner. Each owner should still look at their decision. If one changes, the change follows the rule above.

The source of truth is `ReportProposal/docs/03`–`07` (proposal v9.6, Table 3.1). **[DESIGN.md](DESIGN.md)** explains how the pieces fit and lists the decisions (C1–C12) made where the proposal leaves a gap. Start there.

The libraries for the backend, frontend and Case Graph runtime, and the repo layout, are in **[docs/decisions/stack.md](docs/decisions/stack.md)**.

## Use it

```bash
uv sync                                   # Python 3.12+
uv run pytest -q                          # 81 tests
uv run python scripts/export_schemas.py   # regenerate schemas/
```

## Dev environment

```bash
docker compose up --build    # Postgres 16, SeaweedFS (S3), backend
```

- Backend: http://localhost:8000/docs. `GET /health/ready` says whether Postgres and storage answer.
- S3 storage: http://localhost:8333 (access key `medx`, secret `medx-dev-secret`, dev only). Browse it with any S3 client, e.g. `aws --endpoint-url http://localhost:8333 s3 ls s3://medx-files`.
- Ports, users and passwords can be changed in `.env` (copy `.env.example`).
- Edits under `backend/src` reload on their own.
- Backend tests run without Docker: `cd backend && uv run pytest -q`.

For a Python service (Backend, Case Graph, Gateway), install it from this folder with `uv add ../medx` or `pip install -e ../medx[api]`.

For the Next.js frontend, generate TypeScript types from the spec:

```bash
npx openapi-typescript schemas/openapi.json -o src/api/types.ts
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
