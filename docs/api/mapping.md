# Contract ↔ backend ↔ tasks ↔ roles

What maps to what in the MedX backend, as of 28 Nov 2026 (contract v1.12.0; `backend/tests/test_docs.py` keeps Tables 1 and 2 complete). How to call each endpoint is in [README.md](README.md).

Paths: backend code is under `backend/src/medx_backend/`, backend tests under `backend/tests/`, the contract under `src/medx_contracts/`. Task IDs are in the Notion "Tasks" database. `backend/tests/test_docs.py` fails if a contract or internal endpoint is missing from Table 1 or 2.

Every route is also covered by `test_routes_need_auth.py` (401 without a valid token) and `test_contract.py` (the backend's routes and success codes match the contract).

## Table 1. Contract endpoints

"Who": the `Action` (or scope) in `permissions.py`, then the roles that have it.

| Endpoint | Contract response | Backend (module:function) | Who | Tasks | Status | Tests |
|---|---|---|---|---|---|---|
| `POST /auth/login` | `TokenResponse` | `api/auth.py:login` | anyone; 5 failures / 5 min per username and IP | S1-R61, S2-R48 | built | test_api, test_auth, test_security, test_ops |
| `GET /me` | `User` | `api/auth.py:me` | any staff (`current_user`) | S1-R61 | built | test_api, test_auth |
| `GET /staff` | `list[User]` | `api/auth.py:list_staff` | `read_staff`: all staff | — | built | test_auth, test_routes_need_auth |
| `GET /queue` | `list[QueueEntry]` | `api/patients.py:queue` | `read_patient`: all staff | S1-R62 | built | test_api |
| `GET /medications/catalogue` | `TMTProductMatches` | `api/medications.py:search_medications` | `read_patient`: all staff | — | built | test_contract, test_routes_need_auth, graph/test_fest |
| `POST /medications/screen` | `FestScreeningReport` | `api/medications.py:screen_medications` | `read_patient`: all staff | — | built | test_contract, test_routes_need_auth, graph/test_fest |
| `POST /medications/allergy-check` | `DraftAllergyCheck` | `api/medications.py:check_draft_allergies` | `read_patient`: all staff | — | built | test_pharmacy, graph/test_allergy_classes |
| `POST /patients` | `Patient` | `api/patients.py:create_patient` | `create_patient`: nurse, doctor, admin | S1-R62 | built | test_api |
| `GET /patients/{patient_id}` | `Patient` | `api/patients.py:get_patient` | `read_patient`: all staff | S1-R62 | built | test_api |
| `POST /patients/{patient_id}/encounters` | `EncounterView` | `api/workflow.py:start_visit` → `workflow.py:open_encounter` | `create_patient`: nurse, doctor, admin | — | built | test_contract |
| `GET /patients/{patient_id}/encounters` | `list[EncounterView]` | `api/workflow.py:patient_visits` | `read_patient`: all staff | — | built | test_contract |
| `GET /encounters/{encounter_id}/workflow` | `EncounterWorkflow` | `api/workflow.py:get_workflow` → `workflow.py:workflow_view` | `read_patient`: all staff | — | built | test_contract |
| `POST /encounters/{encounter_id}/actions` | `EncounterActionView` | `api/workflow.py:act` → `workflow.py:apply_command` | Command permission plus work ownership and assignment | — | built | test_contract |
| `GET /work-items` | `list[WorkItemView]` | `api/workflow.py:work_items` → `workflow.py:list_work_items` | `read_patient`: assignment and role filters for clinical staff; `status`, `updated_since`, `limit` | — | built | test_contract, test_managed_workflow |
| `GET /patients/{patient_id}/timeline` | `list[PatientDataItem]` | `api/patients.py:timeline` | `read_patient`: all staff | S1-R62 | built | test_api, test_files |
| `POST /patients/{patient_id}/items` | `ItemCreated` | `api/patients.py:add_item`, rules in `permissions.py:check_item` | by source: `add_item:staff_entry` all staff; `enter_new_order` doctor; `add_item:import` admin | S1-R62, S1-R63, S1-R33 | built; returns a graph ID when the item triggers compilation | test_api, test_auth, test_events, test_runtime |
| `POST /patients/{patient_id}/files` | `FileRef` | `api/patients.py:upload_file`, `storage.py` | `upload_file`: all staff | S1-R60, S1-R62 | built | test_api, test_files |
| `GET /patients/{patient_id}/files/{sha256}` | bytes | `api/patients.py:download_file` | `read_patient`: all staff | S1-R60 | built | test_files, test_security |
| `GET /patients/{patient_id}/graphs` | `list[GraphSummary]` | `api/graphs.py:list_graphs` | `read_patient`: all staff | S1-R64, S1-R67 | built; graph summaries include encounter and experiment metadata | test_api |
| `GET /graphs/{graph_id}` | `GraphDetail` | `api/graphs.py:get_graph` | `read_patient`: all staff | S1-R64, S1-R67 | built | test_api |
| `GET /graphs/{graph_id}/snapshot` | `Snapshot` | `api/graphs.py:get_snapshot` | `read_patient`: all staff | S1-R64, S1-R68 | built | test_api |
| `POST /graphs/{graph_id}/regenerate` | `GraphSummary` | `api/graphs.py:regenerate` | `regenerate`: all staff | S1-R68 | done (experiment graph) | test_runtime |
| `GET /checkpoints` | `list[Checkpoint]` | `api/checkpoints.py:list_checkpoints` → `checkpoints.py:views` | `read_patient`: all staff | S1-R64 | built | test_api |
| `POST /checkpoints/{checkpoint_id}/decision` | `ConfirmedResult` | `api/checkpoints.py:decide` → `checkpoints.py:decide` | `decide_checkpoint`: nurse, doctor, pharmacist, and only the checkpoint's `reviewer_role` (`permissions.py:check_reviewer`) | S1-R64, S1-R63 | built; managed pharmacy sign-off uses the encounter action endpoint | test_api, test_auth, test_events |
| `GET /patients/{patient_id}/confirmations` | `list[ConfirmedResult]` | `api/checkpoints.py:confirmations` | `read_patient`: all staff | S1-R64 | built | test_api |
| `POST /voice/sessions` | `VoiceSession` | `api/voice.py:create_voice_session`, `voice_tokens.py` | `use_voice_session`: all staff | S1-R33, S2-R46 | built | test_voice |
| `POST /encounters/{encounter_id}/voice/sessions` | `VoiceSession` | `api/voice.py:create_encounter_voice_session` | `use_voice_session` and current managed intake | S1-R33, S2-R46 | built | test_workflow_voice_events |
| `GET /voice/sessions` | `list[VoiceSession]` | `api/voice.py:list_voice_sessions` | `use_voice_session`: all staff | S1-R33, S2-R46 | built | test_voice |
| `GET /voice/sessions/{session_id}` | `VoiceSession` | `api/voice.py:get_voice_session` | `use_voice_session`: all staff | S1-R33, S2-R46 | built | test_voice |
| `GET /events` | `text/event-stream` of `Event` | `api/events.py:events` → `live.py:stream` | `read_events`: all staff | S1-R63 | built; managed updates are opt-in | test_events, test_contract, test_workflow_voice_events |

## Table 2. Endpoints not in the contract

Internal endpoints are left out of `openapi.json` and may change without a contract version.

| Endpoint | Response | Backend (module:function) | Who | Tasks | Status | Tests |
|---|---|---|---|---|---|---|
| `GET /internal/voice/sessions/{session_id}` | `WorkerSession` (backend-only, no token) | `api/voice.py:worker_get_session` | `read_voice_work`: scope `voice_sessions:write` | S1-R33 | built | test_voice, test_auth |
| `POST /internal/voice/sessions/{session_id}/claim` | `Claimed` (body `Claim`, backend-only) | `api/voice.py:claim_session` | `claim_voice_session`: scope `voice_sessions:write` | S1-R33 | built | test_voice, test_auth |
| `POST /internal/voice/sessions/{session_id}/status` | `VoiceSession` (body `StatusChange`, backend-only) | `api/voice.py:change_status` | `run_voice_session`: scope `voice_sessions:write` | S1-R33, S2-R46 | built | test_voice, test_auth |
| `POST /internal/voice/sessions/{session_id}/fail` | `VoiceSession` (body `Fail`, backend-only) | `api/voice.py:fail_session` | `run_voice_session`: scope `voice_sessions:write` | S1-R33, S2-R46 | built | test_voice, test_auth |
| `POST /internal/voice/sessions/{session_id}/finalize` | `Finalized` (body `Finalize`, backend-only) | `api/voice.py:finalize_session` | `run_voice_session`, and `add_item:voice_agent` (scope `items:voice`) for the item | S1-R33, S2-R46 | built | test_voice, test_auth |
| `GET /internal/voice/usage` | `UsageLog` (backend-only) | `api/voice.py:usage_log` | `read_voice_usage`: admin | S2-R46 | built | test_voice |
| `GET /internal/audit` | `AuditPage` (backend-only) | `api/audit.py:read_audit` | `read_audit`: admin | S2-R45 | built (audit read; Replay not) | test_audit |
| `GET /health` | `{status, version, contract_version}` | `api/health.py:live` | anyone | S1-R55 | built | test_health |
| `GET /health/ready` | `{status, checks}`; 503 when degraded | `api/health.py:ready` | anyone | S1-R55, S1-R57 | built | test_health |

## Table 3. Roles × actions

From `permissions.py:RULES` and `KIND_SCOPES`. ✓ = allowed. Services can only do actions that name a scope; every other endpoint answers them 403 `staff_only`.

| Action | Nurse | Doctor | Pharmacist | Admin | `voice_agent` service | `case_graph` service |
|---|---|---|---|---|---|---|
| `read_patient` (patients, timeline, graphs, Snapshots, checkpoints, confirmations, queue, file download, medication catalogue and screening) | ✓ | ✓ | ✓ | ✓ | | |
| `create_patient` | ✓ | ✓ | | ✓ | | |
| `complete_encounter` | | ✓ | | | | |
| `refer_to_department` | ✓ | | | | | |
| `hold_prescription` | | | ✓ | | | |
| `record_pharmacy_review` | | | ✓ | | | |
| `call_patient` (dispense work) | | | ✓ | | | |
| `hand_over_medication` (dispense work) | | | ✓ | | | |
| `retry_work_item` (ownership and assignment checks apply to clinical staff) | ✓ | ✓ | ✓ | ✓ | | |
| `add_item:staff_entry` | ✓ | ✓ | ✓ | ✓ | | |
| `enter_new_order` (MedicationList `new_order`) | | ✓ | | | | |
| `record_allergy_history` (AllergyHistory) | ✓ | ✓ | ✓ | | | |
| `record_home_medication_review` (HomeMedicationReview) | ✓ | ✓ | ✓ | | | |
| `record_diagnosis` (EncounterDiagnosis) | | ✓ | | | | |
| `add_item:import` (dataset and synthetic sources) | | | | ✓ | | |
| `add_item:voice_agent` (ClinicalText only, through finalize) | | | | | ✓ `items:voice` | |
| `upload_file` | ✓ | ✓ | ✓ | ✓ | | |
| `decide_checkpoint` (also must match `reviewer_role`) | ✓ | ✓ | ✓ | | | |
| `regenerate` | ✓ | ✓ | ✓ | ✓ | | |
| `use_voice_session` | ✓ | ✓ | ✓ | ✓ | | |
| `read_events` | ✓ | ✓ | ✓ | ✓ | | |
| `read_staff` | ✓ | ✓ | ✓ | ✓ | | |
| `read_audit` | | | | ✓ | | |
| `read_voice_usage` | | | | ✓ | | |
| `read_voice_work`, `claim_voice_session`, `run_voice_session` (internal worker endpoints) | | | | | ✓ `voice_sessions:write` | |
| write graphs, runs and outputs (no endpoint yet) | | | | | | ✓ `graphs:write` |
| `GET /me` | ✓ | ✓ | ✓ | ✓ | | |

## Table 4. Contract types → tables → endpoints

Tables are in `models.py`; migrations in `backend/migrations/versions/`. The read-only legacy history is projected from the existing timeline and graph records. Clinical records are stored whole as JSONB (`payload`, `graph`, `snapshot`) plus indexed columns. Postgres triggers prevent updates and deletes in `data_items`, `outputs`, `checkpoint_decisions`, `audit_log`, `events`, `voice_usage`, and `encounter_actions`. Only the `status` column can change in `graphs`.

| Contract type | Table: main columns | Written by | Read by |
|---|---|---|---|
| `EncounterView` | `encounters` (patient, opening actor and time, retirement time, revision) | encounter creation and closure, workflow reconciliation | encounter history and workflow |
| `EncounterActionView` | `encounter_actions` (actor, command scope, references to work and exact evidence or order, saved receipt) | staff workflow and managed checkpoint decisions | encounter workflow and command replay |
| `WorkItemView` | `work_items` (encounter, owner, assignee, status, revision, compile attempt, checkpoint or order) | workflow and runtime reconciliation | worklist, encounter workflow, queue and checkpoint discovery |
| `User` | `users`: user_id, username, display_name, role, password_hash, active | seed, admin CLI | `POST /auth/login`, `GET /me`, `GET /staff`, every auth check |
| (none) service account | `service_accounts`: service_id, name, kind, scopes, key_hash, active | admin CLI | every request with an `mxs_` token |
| `Patient`, `PatientCreate` | `patients`: patient_id, display_name, sex, age_years, encounter_id, synthetic, created_by; internal `external_speech_ok` (not in the contract) | `POST /patients`, seed; `external_speech_ok` only by the seed and `admin allow-external-speech` | `GET /patients/{patient_id}`, `GET /queue`, every patient lookup |
| `PatientDataItem` (including `ConfirmedResult`) | `data_items`: payload, item_id, patient_id, data_type, source_kind, data_policy, event_time, available_at, request_hash, author_id or author_service_id, `seq` (per-patient save order, assigned under the patient's advisory lock; compile jobs cut their Snapshot at the trigger's seq) | `POST /patients/{patient_id}/items` (not `voice_agent`), voice finalize (the intake ClinicalText), `POST /checkpoints/{checkpoint_id}/decision` (the ConfirmedResult), seed | timeline, confirmations, `GET /queue` (decided roles), voice finalize (replay check) |
| `FileRef` | `files`: uri, patient_id, sha256, content_type, size_bytes, uploaded_by; bytes in S3 at `patients/{patient_id}/{sha256}` | `POST /patients/{patient_id}/files`, seed | `GET /patients/{patient_id}/files/{sha256}`, `POST .../items` (`unknown_file` check) |
| `CaseGraph`, `Snapshot`, `GraphSummary` | `graphs`: graph, snapshot, version, parent_graph_id, reason, status, assessment_time, snapshot_hash | Compile jobs, Regenerate, seed, runtime and decision status changes | `/patients/{patient_id}/graphs`, `/graphs/{graph_id}`, `/graphs/{graph_id}/snapshot`, checkpoints, queue |
| `NodeRun` | `node_runs`: graph_id, node_id, status, cache_key, output_ids, gateway_call_ids, started_at, finished_at, error | Compile job initialization, Postgres RunStore, checkpoint decision and seed | `GET /graphs/{graph_id}`, checkpoints, queue |
| `NodeOutput` | `outputs`: payload, output_type, data_policy, produced_at, origin (`node` or `staff_edit`), cache_key | Postgres RunStore, staff edits and seed | `GET /graphs/{graph_id}`, checkpoints |
| Model Gateway attempt | `gateway_calls`: call_id, graph_id, node_id, provider_name, revision, status, attempt, outcome | `PostgresCallSink` on provider attempts | Internal model-call log. `GET /graphs/{graph_id}` returns references via `node_runs[].gateway_call_ids`. |
| `Checkpoint` | derived: `node_runs` (human checkpoint nodes) + `graphs` + `outputs` + `checkpoint_decisions` | — | `GET /checkpoints`, `GET /queue` |
| (none) decision record | `checkpoint_decisions`: graph_id, node_id, confirmation_item_id, actor_id, decided_at | `POST /checkpoints/{checkpoint_id}/decision` | checkpoints (decided or not), queue |
| `QueueEntry` | derived: `patients`, `graphs`, `node_runs`, `checkpoint_decisions`, `data_items` | — | `GET /queue` |
| `VoiceSession` | `voice_sessions`: session_id, patient_id, mode, language, status, expires_at, result_item_id, error, created_by, ended_at, data_policy, speaker_identity, generation, worker_id, worker_service_id, claimed_at, extracting_deadline, encounter_id (token never stored) | `POST /voice/sessions`, the worker's internal endpoints, the voice loop's sweep and the same check on any read | voice endpoints |
| (none) voice outbox | `voice_outbox`: kind (`dispatch`, `delete_room`), session_id, room, request_id, status (`pending`, `sent`, `skipped`, `failed`), attempts, not_before, error, dispatch_id | `POST /voice/sessions` (dispatch); every final status (delete_room) | the voice loop (`runtime/voice.py`), which calls LiveKit |
| (none) voice usage | `voice_usage`: event (`minted`, `extracting`, `completed`, `failed`, `expired`), actor, usage numbers | voice create and reads (`minted`), status changes | `GET /internal/voice/usage` |
| `Event` | `events`: id, at, type, patient_id, graph_id, node_id, item_id, session_id | Item, voice and decision handlers, compile jobs and the Postgres RunStore ([event guide](events.md)) | `GET /events` |
| (none) audit entry | `audit_log`: at, actor_id, action, patient_id, target_id, detail | every write, logins, failed logins, admin CLI | `GET /internal/audit` |
| `TokenResponse`, `ItemCreated`, `Problem`, `LoginRequest`, `DecisionRequest`, `RegenerateRequest`, `VoiceSessionRequest` | not stored | — | — |

## Table 5. Tasks → what exists → what is left

| Task | Title (owner) | In the repo | Left |
|---|---|---|---|
| S1-R24 | Define target behaviours (Wan, Nano) | `docs/R24-target-behaviours.md`, `src/medx_contracts/model_io.py`, `schemas/model/` | Nothing in the API |
| S1-R33 | LiveKit Agents setup, audio transport (Wan, Nano) | Backend part: `api/voice.py`, `voice_lifecycle.py`, `voice_tokens.py`, `livekit_api.py`, `runtime/voice.py` (sweep, dispatch, room deletion), `MEDX_LIVEKIT_*` (incl. `MEDX_LIVEKIT_INTERNAL_URL`) and `MEDX_VOICE_*` in `config.py` | The worker (`voice/`): run against a live LiveKit server |
| S1-R52 | Data types + node types (Phu, Wan, Team) | `src/medx_contracts/` (`common.py`, `data.py`, `outputs.py`, `nodes.py`, `graph.py`, `snapshot.py`), `schemas/*.json` | Department becomes an enum once D9 is decided (C8, a breaking change) |
| S1-R53 | API contract / OpenAPI spec (Phu, Wan, Team) | `src/medx_contracts/api.py`, `schemas/openapi.json`, `CHANGELOG.md`, `docs/api/` | Pagination (below); the open questions in [README.md](README.md#open-questions) |
| S1-R54 | Repo, branching, CI (Nui) | `.github/workflows/ci.yml` | Branch protection and collaborators |
| S1-R55 | Docker / compose dev environment, backend stack, deploy and CI/CD (Nui, Wan) | `docker-compose.yml`, `backend/Dockerfile`, CI image build, `/health*` | CD; frontend and `livekit-server` services |
| S1-R56 | GPU server access + secrets management (Wan) | `.env.example`; secrets only in env files outside git; `MEDX_GATEWAY_*` settings | Nothing in the backend |
| S1-R57 | Staging environment + logging (Nui, Wan) | `docker-compose.staging.yml`, `docs/staging.md`, `middleware.py`, `logs.py` | A staging host; deploys are by hand (no CD) |
| S1-R58 | DB schema + migrations (Nui) | `models.py`, `backend/migrations/versions/`, including runtime and model-call tables | See the tracker for review status |
| S1-R59 | Seed DB with simulated patients (Nui) | `seed.py`: 4 users, `p-demo-001`, its items, the T1 graph | More simulated patients; T2 and T3 graphs |
| S1-R60 | Object storage for images / audio (Nui, Wan) | `storage.py`, upload and download in `api/patients.py` | Uploads by the Voice Agent service (README open question 4) |
| S1-R61 | Auth + role-based permissions (Nui) | `permissions.py`, `deps.py`, `security.py`, `api/auth.py`, `admin.py` | The "not done yet" list in `docs/security.md` (MFA, revocation) |
| S1-R62 | Patient data CRUD + file upload endpoints (Nui) | `api/patients.py` | Pagination. No update or delete, by design (C12) |
| S1-R63 | Trigger compile on new data; push results to UI (Nui, Wan) | `runtime/jobs.py` (compile job with the item), `compile_trigger.py` (wake-up), `events.py`, `live.py`, `api/events.py` | Nothing |
| S1-R64 | Confirmation log endpoints (Nui) | `checkpoints.py`, `api/checkpoints.py` | Nothing |
| S1-R65 | Graph Compiler (Nui) | `medx_graph.compiler` and `runtime/jobs.py` build a graph from the trigger's Snapshot and save its node runs and event | See the [walkthrough](../clinical-front-door-walkthrough.md) for current handler coverage |
| S1-R66 | Graph Executor (Nui) | `medx_graph.executor`; backend: `runtime/runner.py` (in-process worker, recovery scan), `runtime/runstore.py` (leases) | Nothing in the backend |
| S1-R67 | Output Store (Nui) | `outputs` table, `runtime/runstore.py` (`PostgresRunStore`: outputs, runs, cache lookups) | Nothing |
| S1-R68 | Replay & Regenerate (Nui) | `GET /graphs/{graph_id}/snapshot`; `POST /graphs/{graph_id}/regenerate` (experiment graphs) | Replay |
| S1-R70 | Fixed I/O schema + log every model call (Nui) | `model_io.py`, `schemas/model/`; `gateway/`; backend `gateway_calls` table (`runtime/gateway.py:PostgresCallSink`) | A read endpoint for the call log |
| S1-R71 | Provider adapters (Nui) | Gateway PoC `gateway/` (`registry.py`, `gateway.py`) | What to keep from the PoC; external Providers |
| S1-R72 | Data policy: block MIMIC data from external providers (Nui) | `check_graph()`, `gateway_refusal()` in the contract; Gateway PoC `policy.py` | Enforcing it in the real Gateway |
| S2-R45 | Audit log + Replay API (Phu, Wan, Team) | `audit_log` table, `api/audit.py` | Replay API; auditing reads (`docs/security.md`) |
| S2-R46 | Realtime voice session tokens + usage log (Phu, Wan, Team) | `api/voice.py`, `voice_tokens.py`, `voice_usage` table | Real usage numbers from the worker (needs S1-R33) |
| S2-R47 | Performance (Phu, Wan, Team) | `backend/scripts/load_check.py`; indexes migration of 18 Nov 2026 | Pagination; load with the Executor running |
| S2-R48 | Security review (Phu, Wan, Team) | `docs/security.md`, `SecurityHeaders` in `middleware.py`, `LoginLimiter` in `security.py` | The "not done yet" list and the checklist in `docs/security.md` |
| S2-R49 | Demo deployment + monitoring + DB backups (Phu, Wan, Team) | Nothing | Everything |

The Gateway PoC in `gateway/` is a starting point for S1-R70 to R72, which are Nui's.

## Lists that will need pagination

These return every row today. Adding paging parameters is a contract change (a minor version if the parameters are optional).

| Endpoint | Grows with |
|---|---|
| `GET /queue` | patients |
| `GET /checkpoints?status=decided` | every decided checkpoint, all patients |
| `GET /patients/{patient_id}/timeline` | a patient's items |
| `GET /patients/{patient_id}/confirmations` | a patient's decisions |
| `GET /patients/{patient_id}/graphs` | a patient's graph versions |
| `GET /voice/sessions` | a patient's voice sessions |

`GET /internal/audit` already pages (`before`, `next_before`); `GET /internal/voice/usage` has `limit` only.
