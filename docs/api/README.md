# MedX backend API guide

The [Clinical Front Door walkthrough](../clinical-front-door-walkthrough.md) follows a nurse, doctor and pharmacist through a synthetic visit and identifies each API call, event and model-backed step.

For people who build the Clinical Dashboard and the Voice Agent. The current contract is
**v1.13.0**. See [home medication review and screening](../tmt-reconciliation.md)
for the catalogue and medication screening endpoints.

- The contract is the source of truth for types: `src/medx_contracts/api.py` and the exported [`schemas/openapi.json`](../../schemas/openapi.json). Generate frontend types from it; don't copy them from here.
- Who may call what is in one file: `backend/src/medx_backend/permissions.py`.
- [mapping.md](mapping.md) maps each endpoint to its code, permission, tasks and tests. [events.md](events.md) lists the live event types.

## Contents

1. [Run it](#run-it)
2. [Auth](#auth)
3. [Conventions](#conventions): errors, request ids, retries, server-owned fields
4. [Endpoints](#endpoints): auth, patients and items, managed encounters, files, graphs and Snapshots, checkpoints, queue, live events, voice sessions, health
5. [Internal endpoints](#internal-endpoints) (not in the contract)
6. [Open implementation and verification work](#open-implementation-and-verification-work)
7. [Open questions](#open-questions)

## Run it

```bash
docker compose up --build        # Postgres 16, SeaweedFS (S3) and the backend
curl -s localhost:8000/health    # {"status":"ok","version":"0.1.0","contract_version":"1.7.0"}
```

- **Base URL:** `http://localhost:8000` in dev. There is no path prefix and no version prefix.
- **Interactive docs:** `http://localhost:8000/docs` (Swagger) and `/redoc`, in dev only. Outside dev they are off unless `MEDX_DOCS_ENABLED=true` ([staging.md](../staging.md)).
- **Demo data** (dev only, added on startup): users `nurse-demo`, `doctor-demo`, `pharmacist-demo`, `admin-demo`; the synthetic patient `p-demo-001` with its items; the T1 graph `g-demo-t1` waiting at the nurse checkpoint `g-demo-t1:nurse_check`.
- **Demo password:** `MEDX_DEMO_PASSWORD`, default `medx-demo`. That default is for dev only; staging has no demo users.
- **CORS:** origins from `MEDX_CORS_ORIGINS` (default `http://localhost:3000`). Methods `GET` and `POST`. Request headers `Authorization`, `Content-Type`, `Last-Event-ID`, `If-None-Match`, `X-Request-ID`. The browser can read `X-Request-ID`, `Retry-After` and `ETag`.

The examples below use these shell variables:

```bash
B=http://localhost:8000
TOKEN=$(curl -s $B/auth/login -H 'content-type: application/json' \
  -d '{"username":"nurse-demo","password":"medx-demo"}' | jq -r .access_token)
A="Authorization: Bearer $TOKEN"
```

## Auth

Every endpoint needs a bearer token, except `/health`, `/health/ready` and `/auth/login`. Tokens go in the `Authorization` header only, never in the URL.

There are two kinds of caller. A staff token never works as a service token, and the other way round.

| Caller | Token | Gets it from | Carries |
|---|---|---|---|
| Staff (nurse, doctor, pharmacist, admin) | JWT | `POST /auth/login` | a role |
| Service (Voice Agent, Case Graph Compiler/Executor) | `mxs_...` | the admin CLI | scopes |

### Staff login

`POST /auth/login` with a `LoginRequest`; returns a `TokenResponse`.

```bash
curl -s $B/auth/login -H 'content-type: application/json' \
  -d '{"username":"nurse-demo","password":"medx-demo"}'
# {"access_token":"eyJ...","token_type":"bearer","expires_at":"2026-11-18T14:10:00Z",
#  "user":{"user_id":"nurse-demo","display_name":"Demo Nurse","role":"nurse"}}
```

- The token is an HS256 JWT with `iss` = `medx-backend`, `aud` = `medx-dashboard`, `sub` (the user id), `role`, `iat` and `exp`. The backend allows 30 s of clock difference.
- It lasts `MEDX_JWT_TTL_MINUTES`, default 720 (12 hours). There is no refresh endpoint: log in again before `expires_at`.
- Tokens can't be revoked one by one. Deactivating the user stops all their tokens at once, because the user is looked up on every request.
- A wrong username, a wrong password and an inactive user all get the same 401 `bad_credentials`.
- **Rate limit:** 5 failed logins for one username from one IP within 5 minutes get 429 `too_many_attempts` with a `Retry-After` header (seconds) until the window passes. During that time even the right password gets 429. A successful login clears the count. The count is in memory per process (`MEDX_LOGIN_MAX_FAILURES`, `MEDX_LOGIN_FAILURE_WINDOW_SECONDS`).
- Each login and each failed login writes an audit entry.

`GET /me` returns the logged-in `User`. `GET /staff` lists every staff `User`, inactive ones included, so a client can show who acted on a record. A service token gets 403 `staff_only` on both.

```bash
curl -s $B/me -H "$A"     # {"user_id":"nurse-demo","display_name":"Demo Nurse","role":"nurse"}
```

### Service accounts

Machine callers use service tokens, never staff logins. They are made with the admin CLI; there is no HTTP endpoint for accounts.

```bash
docker compose exec backend python -m medx_backend.admin create-service --name voice-1 --kind voice_agent
docker compose exec backend python -m medx_backend.admin list
# also: deactivate-service, create-user, set-password, deactivate-user
docker compose exec backend python -m medx_backend.admin allow-external-speech p-0123456789ab   # asks to confirm
```

- `allow-external-speech <patient_id>` lets a synthetic role-play patient's new voice sessions use external speech services (see [voice sessions](#voice-sessions-designmd-c7)). It asks you to type the patient id again, and writes an audit entry (`patient_external_speech_allowed`). `deny-external-speech <patient_id>` clears it. Never use it for de-identified or real patients.

- `create-service` prints the token once, on stdout. Only its sha256 is stored. Keep it in the service's own env file, never in git or chat.
- `--scope` narrows the scopes; by default the account gets every scope its kind may have:

| Kind | Scopes it may have | What they allow |
|---|---|---|
| `voice_agent` | `items:voice` | save the intake `ClinicalText` with a session's finalize |
| | `voice_sessions:write` | the worker's endpoints under `/internal/voice/sessions/{session_id}` (read, claim, status, fail, finalize) |
| `case_graph` | `graphs:write` | nothing yet; for the Compiler/Executor (S1-R65, S1-R66) |

- A service token on a staff endpoint gets 403 `staff_only`. A staff token on a service endpoint gets 403 `service_only`. A service without the scope gets 403 `forbidden`.
- A deactivated service is locked out at once.

## Conventions

### Errors

Every error has the contract's `Problem` shape: `{"detail": "<what went wrong>", "code": "<code>" | null}`. Branch on `code`, not on `detail`. `detail` is for people and may change. It names fields and rules, never the values you sent.

| Status | `code` | Meaning |
|---|---|---|
| 401 | `unauthorized` | No token, a bad or expired token, an unknown or inactive service token, or a deactivated user. Has `WWW-Authenticate: Bearer` |
| 401 | `bad_credentials` | Login failed: wrong username or password, or inactive user |
| 403 | `forbidden` | Your role or scope may not do this. `detail` says which role or scope is needed |
| 403 | `staff_only` | A service token on a staff endpoint |
| 403 | `service_only` | A staff token on a service endpoint |
| 403 | `wrong_reviewer` | The checkpoint belongs to another role, e.g. a doctor deciding the nurse checkpoint |
| 422 | `checklist_incomplete` | A handover must list every double-check item (`DispenseCheck`) exactly once |
| 422 | `receiver_name_required` | A handover to a relative needs the relative's name |
| 403 | `not_prescribing_doctor` | Only the original prescriber may submit the linked replacement for a held order batch |
| 404 | `not_found` | The patient, graph, checkpoint, file or voice session doesn't exist |
| 404 | `graph_pending` | The graph id came from `ItemCreated` and its compile job hasn't finished; it appears with a `graph_compiled` event |
| 404 | `compile_failed` | The graph id came from `ItemCreated` and its compile failed; `detail` gives the Compiler's reasons |
| 409 | `id_conflict` | An `item_id` is already used by a different item, or an edited output's stored id (`edit-` + its `output_id`) already exists |
| 409 | `already_decided` | Someone already decided this checkpoint; the first decision wins |
| 409 | `stale_pharmacy_review` | Orders, a staff-reviewed home list or the allergy history changed. Open the newer pharmacy report. |
| 409 | `stale_medication_evidence` | A newer assessment exists. Load the latest allergy or home-medication record for the visit. |
| 409 | `not_waiting` | The checkpoint's node is not waiting for a decision |
| 409 | `active_session_exists` | The patient already has an active voice session; `detail` names it |
| 409 | `stale_encounter` | The managed encounter has changed or its intake has been retired. Refresh the patient's managed encounters. |
| 409 | `encounter_route_required` | Use the explicit managed encounter voice route to start this intake. |
| 409 | `active_encounter` | An existing managed intake still holds the patient's current slot |
| 409 | `active_voice_session` | An active or extracting voice session blocks visit rollover or completion |
| 409 | `encounter_required` | A new staff item must name a managed encounter belonging to the patient |
| 409 | `encounter_closed` | A recorded no-medication or pharmacy disposition closes prescribing for that encounter. |
| 409 | `pending_review_exists` | A required nurse handoff or a current clinical review is incomplete |
| 409 | `active_orders_exist` | The encounter has active prescriptions and cannot be completed as a no-medication visit |
| 409 | `active_hold` | This prescription batch is already on hold |
| 409 | `idempotency_conflict` | The actor already used this command ID in the same command scope with a different request |
| 409 | `invalid_transition` | The action requires a different work state, such as a current pharmacy review or a current failed stage |
| 409 | `review_blocked` | A required review has not become actionable or has a blocking condition |
| 409 | `stale_checkpoint` | The checkpoint no longer targets the current managed review. Refresh the encounter workflow. |
| 409 | `stale_work_item` | The work revision has changed or the work is no longer active |
| 409 | `already_dispensed` | The medicine for this visit was already handed over |
| 409 | `stale_prescription` | A newer prescription revision exists than the one the pharmacist signed. It needs a new pharmacy review. |
| 409 | `newer_review_pending` | New evidence started a newer pharmacy review. Sign it before dispensing. |
| 409 | `patient_not_called` | Record a call to the patient before handover |
| 409 | `use_encounter_action` | Record a managed pharmacy review through `POST /encounters/{encounter_id}/actions` |
| 409 | `livekit_not_allowlisted` | The voice session is `local_only` and the LiveKit URLs (`MEDX_LIVEKIT_URL` and the server API URL) are not on `MEDX_VOICE_LOCAL_ONLY_ALLOWLIST`: no session, dispatch or token |
| 409 | `bad_transition` | The voice worker asked for a status change the lifecycle doesn't allow, or finalized a session that isn't `extracting` or with another item (internal) |
| 409 | `session_not_active` | The voice worker tried to claim a session that is no longer `active` (internal) |
| 409 | `already_claimed` | Another worker already claimed this voice session (internal) |
| 409 | `stale_generation` | The voice worker's `generation` isn't the session's current claim, the session isn't claimed yet, or another service account claimed it (internal) |
| 413 | `too_large` | Upload is bigger than `MEDX_MAX_UPLOAD_MB` (default 512) |
| 415 | `unsupported_type` | Upload content type is not allowed |
| 422 | `validation_error` | The body, query or header doesn't match the contract (wrong type, unknown field, naive timestamp, voice `language` over 32 characters...) |
| 422 | `wrong_patient` | The item's `patient_id` differs from the one in the path, or from the voice session's patient |
| 422 | `use_voice_finalize` | A `voice_agent` item on `POST /patients/{patient_id}/items`; the Voice Agent saves it with its session's finalize |
| 422 | `wrong_session` | The finalize item's `source` isn't `voice_agent` with `record_id` = the session id (internal) |
| 422 | `wrong_encounter` | The staff item names another patient's encounter, or the finalize item names an encounter different from the voice session's |
| 422 | `invalid_evidence_check` | The latest-item check applies to allergy or home medication assessments on a managed visit |
| 422 | `invalid_report_time` | The server report time flag applies to staff-entered lab results |
| 422 | `empty_order_list` | A managed prescription must contain at least one medication |
| 422 | `managed_order_requires_staff` | A managed prescription must be entered by a staff doctor. Import cannot create a managed new order. |
| 422 | `invalid_order_target` | The requested batch is outside the active prescription set of the pharmacy review |
| 422 | `policy_too_open` | The finalize item's `data_policy` is less strict than the session's (internal) |
| 422 | `bad_source` | An item with source `human_checkpoint`; those only come from a checkpoint decision |
| 422 | `unknown_file` | The item's `FileRef` wasn't uploaded for this patient with this sha256 |
| 422 | `file_policy_downgrade` | The item is `external_allowed`, but an earlier item with the same file is `local_only`; it must be `local_only` too |
| 422 | `reviews_mismatch` | A decision doesn't review every output shown exactly once |
| 422 | `bad_text` | A new staff `ClinicalText` is empty after trimming, has a NUL character or is over 20000 characters |
| 422 | `bad_edit` | An edit changes the output type, graph or node, two edits share an `output_id`, an edit's `output_id` is longer than 123 characters, an Alerts output is edited (staff confirm or reject red flags, they cannot rewrite them), or a DepartmentSuggestion is edited or confirmed with a department that isn't a `ReferralDepartment` code |
| 422 | `bad_result_item` | The voice worker's finalize item isn't a ClinicalText (internal) |
| 429 | `too_many_attempts` | Too many failed logins; wait `Retry-After` seconds |
| 500 | `internal_error` | A bug. `detail` is only "internal server error"; report the `X-Request-ID` |
| 422 | `regenerate_invalid` | Regenerate can't build the child graph: an unknown node, a removed node that isn't a Reader, or a Provider the profile doesn't approve for that slot or with other params. (An ablation may leave Red-flag with no input: it then raises its coverage Alert.) `detail` lists every reason |
| 502 | `storage_error` | The file is recorded but object storage didn't return it |
| 503 | `catalogue_unavailable` | The local TMT product catalogue could not be loaded |
| 404, 405 | `null` | Unknown path or wrong method (framework errors have no code) |

### Request ids

Every response has an `X-Request-ID` header. Send your own (1–64 characters of `A–Z a–z 0–9 . _ -`) and it is kept; otherwise the backend makes one. When something goes wrong, report this id: the access log has one line per request with it.

### Retries and idempotency

| What | Same request again | Different request, same id |
|---|---|---|
| `POST /patients/{patient_id}/items` | 201 with the same `ItemCreated`; nothing new is stored, no new event, no compile trigger | 409 `id_conflict` |
| `POST /patients/{patient_id}/files` | 201 with the same `FileRef` (same bytes for the same patient) | n/a: the id is the sha256 |
| `POST /patients/{patient_id}/encounters` | 201 with the original encounter receipt for the actor, patient and command ID | 409 `idempotency_conflict` |
| `POST /encounters/{encounter_id}/actions` | 201 with the original action receipt for the actor, encounter and command ID | 409 `idempotency_conflict` |
| `POST /checkpoints/{checkpoint_id}/decision` | 409 `already_decided`: the first decision wins, even if it was yours | 409 `already_decided` |
| `POST /voice/sessions` | 409 `active_session_exists` while the first is active; use the session named in `detail` | n/a |
| `POST /internal/voice/sessions/{session_id}/claim` | 200 with the same `generation` for the same `worker_id` | 409 `already_claimed` for another worker |
| `POST /internal/voice/sessions/{session_id}/status` and `/fail` | 200 with the session; nothing new is recorded (usage numbers in the repeat are ignored) | 409 `bad_transition` |
| `POST /internal/voice/sessions/{session_id}/finalize` | 200 with the same result; same item id and content, `available_at` and `event_time` ignored | 409 `bad_transition` (or `id_conflict` for an id another item uses) |
| `POST /patients` | creates another patient: the server makes the id, so don't retry blindly | n/a |

"The same item" means the same field values as you sent them, `available_at` included, even though the server replaces `available_at` for live entries. Keep the body you sent and resend exactly that. The same instant in another timezone offset counts as the same.

### Server-owned fields (DESIGN.md C5)

The client sends these, because the types require them, but the server decides them:
- `available_at` of live items (`staff_entry` and `voice_agent` sources) becomes the receipt time. Imported items keep their own.
- A staff entry with an omitted or null `encounter_id` uses the patient's current encounter. An explicit encounter ID is preserved. Imported records keep their original encounter, including null.
- To replace a new-order MedicationList, send the complete new list and its predecessor's item ID in `supersedes_item_id`. The predecessor must already exist in the same encounter and cannot have a later `available_at`. An invalid target returns 422 `invalid_order_target`. A second replacement of the same target returns 409 `order_already_replaced`. For a managed encounter, the predecessor needs an open hold (409 `invalid_transition`) and the replacement must come from the original prescriber (403 `not_prescribing_doctor`).
- `ordered_by` of a doctor's new-order MedicationList becomes the doctor's user id.
- The author of an item is the caller (stored with the item, not in its JSON).
- In a checkpoint decision: the ConfirmedResult's `item_id`, actor, role, times and `data_policy` (most restrictive of every output reviewed, rejections included). An edited output gets `produced_at` = now and the original's `data_policy`.
- Patient ids (`p-...`) and voice session ids (`vs-...`).

Client-made ids are `item_id` and the `output_id` of an edit. Records are never updated or deleted (C12): a correction is a new item.

### Times

Every timestamp is ISO 8601 with a timezone; a timestamp without one gets 422. The backend answers in UTC.

## Endpoints

### Managed encounters and work items

- `POST /patients/{patient_id}/encounters` opens an encounter. Send a client-generated
  `command_id` and the patient's `encounter_id` as `expected_current_encounter_id`. Send `null` when the
  patient has no encounter pointer. A managed intake awaiting its nurse handoff or an active voice
  session blocks opening.
  Replaying the same command returns the original encounter receipt.
- `GET /patients/{patient_id}/encounters` lists managed encounters, including retired intakes. Use
  `GET /encounters/{encounter_id}/workflow` for the visit's work, action history and recorded alerts.
  Retirement marks the end of the intake slot. Prescribing or review work can still be active on that visit.
- Staff History also reads earlier records from the patient timeline and graph list. Graph summaries expose
  `encounter_id` and `experiment` so staff can read historical evidence and exclude experiment graphs.
  History can include evidence with no recorded visit ID. It does not create or modify encounters.
- The workflow read gives the current prescription batch IDs under `active_order_ids` and the latest attempt for
  each stage under `reviews`. Each attempt may include a `failure_code`. When a replacement is pending or failed,
  `last_usable_graph_id` and `last_usable_checkpoint_node_id` preserve the prior target. Inspect it through
  `GET /graphs/{graph_id}`. `stale_reason` explains the newer attempt. `available_commands` gives action options for the signed-in
  staff member with each work ID and revision. Writes recheck those options against the current workflow.
  `alert_graph_ids` maps alert output IDs to the live graphs that used them, including cache hits.
  A cached output retains its original graph ID.
  A failed Reader that leaves a T1 or T2 abstention reports `reader_failed` and can be retried. An abstention
  caused by missing evidence remains available for staff review.
- `GET /work-items` returns open or blocked work. Clinical staff see their own role's unassigned work and
  work assigned to them. Admins can list across roles or filter with `role`. The optional `encounter_id`
  scopes the list to a visit. Pass `status=completed` (repeatable, e.g. with `status=superseded`) to list
  past work instead, `updated_since` to keep work last changed at or after a time, and `limit` (1–500) to
  get only the newest changes, newest first. The same role and assignment rules apply. Work history on the
  encounter also includes `completed` and `superseded` records. Use the work revision and its graph,
  checkpoint or order reference for display and actions.
- `POST /encounters/{encounter_id}/actions` takes `command_id`, `work_item_id`, `expected_revision`
  and a `kind`. The nurse can use `refer_to_department` with a `department` and optional `rationale`
  during intake, including before processing or while a T1 review is blocked. Doctor work becomes available
  from that staff decision. The `nurse_handoff` receipt records its manual source, selected department and T1
  basis if present. `current_handoff_action_id` points to the valid receipt. A new T1 evidence version requires
  a new handoff. The doctor uses `complete_no_medication` with an optional note. The pharmacist uses
  `hold_prescription` with an exact `order_item_id` and reason, or `record_pharmacy_review` with a
  checkpoint decision. An authorized caller can `retry_stage` against current failed work. A committed
  command returns its saved action when replayed. Encounter-opening requests and work actions use separate
  command ID namespaces. Refresh the workflow after a stale revision conflict.
- Signing the pharmacy review (`record_pharmacy_review`) creates a `dispense` work item for pharmacists. The
  same pharmacist or another one may take it. It has three commands, all pharmacist-only, listed in
  `available_commands` while the work is open:
  - `call_patient` with an optional `note` saves a `patient_called` action. Its `created_at` is the time of the
    call. Send it again after each call that gets no answer.
  - `hand_over` needs at least one earlier call for the current signed review (`patient_not_called`). After a
    new review is signed, call the patient again. It carries `checklist` (every `DispenseCheck`: right patient,
    right medicine, right strength and dose, right quantity, label and directions, counselling and allergies
    re-confirmed), `received_by` (`patient` or `relative`), `receiver_name` (required for a relative) and an
    optional `note`. It saves a `dispensed` action, completes the work item and takes it out of the queue.
  - Both actions copy `reviewed_order_ids` and `snapshot_hash` from the signed review and point to it with
    `related_action_id`. They are refused with 409 when no review is signed, when the active prescription batches
    differ from the signed ones (`stale_prescription`), when new evidence started a newer review
    (`newer_review_pending`) or after handover (`already_dispensed`). A `dispensed` action marks the visit
    "Dispensed / completed".
- After the first managed encounter is created for a patient, new staff evidence requests on
  `POST /patients/{patient_id}/items` must name an explicit managed `encounter_id`.
  Model-assisted referrals and clinical review use the checkpoint decision endpoint. A nurse's confirmed or
  edited department suggestion records the handoff. Acknowledging an abstention or rejecting the department
  suggestion saves the review and leaves the nurse free to choose a department manually.
  To revise a held prescription, the original prescribing doctor submits a nonempty replacement with
  `supersedes_item_id` pointing to the held order. Pharmacy reviews use `record_pharmacy_review`.
- For a guarded allergy or home-medication assessment, pass `expected_latest_item_id` on the item write.
  An empty value expects no existing assessment of that type in the visit. The server checks under the
  patient write lock. Replaying a committed item returns its original receipt.
- Staff lab entries without a source report time can pass `use_server_lab_report_time=true` and a
  schema-valid timestamp. The backend sets `results[].reported_at` and `available_at` to its receipt time.
- `POST /encounters/{encounter_id}/voice/sessions` starts Thai Cascade voice intake for the explicit
  current managed encounter. The request defaults to `{"mode":"cascade","language":"th"}`.
- Subscribe to `GET /events?workflow=true` for `workflow_updated`. On reconnect or after an update,
  fetch the relevant worklist and encounter workflow again.

"Who" names the `Action` in `permissions.py` and the roles that have it. Every endpoint can also answer 401, 403 and 422 as above. Contract types are in `src/medx_contracts/` (most in `api.py`).

### Auth

| Method and path | Who | Body → response | Codes |
|---|---|---|---|
| `POST /auth/login` | anyone | `LoginRequest` → `TokenResponse` | 200, 401, 422, 429 |
| `GET /me` | any staff | → `User` | 200, 401, 403 |
| `GET /staff` | any staff | → `list[User]`, by user ID, inactive accounts included | 200, 401, 403 |

### Patients and items

| Method and path | Who | Body → response | Codes |
|---|---|---|---|
| `POST /patients` | `create_patient`: nurse, doctor, admin | `PatientCreate` → `Patient` | 201 |
| `GET /patients/{patient_id}` | `read_patient`: all staff | → `Patient` | 200, 404 |
| `GET /patients/{patient_id}/timeline?until=` | `read_patient` | → `list[PatientDataItem]` | 200, 404 |
| `POST /patients/{patient_id}/items` | depends on the item's source (below) | `NewDataItem` → `ItemCreated` | 201, 404, 409, 422 |

- `POST /patients` always marks the patient `synthetic: true` (no real patients until a hospital data agreement exists). It writes a patient.
- The timeline is every item, `ConfirmedResult` included, ordered by `available_at`. `until` keeps items with `available_at` ≤ `until`. Decisions on experiment graphs (Regenerate / Ablation) are left out: they are not live patient data (the decision response returns them).
- `EncounterDiagnosis` is the doctor's diagnosis for one encounter (`diagnoses`: text, optional `icd10`, exactly one `primary`). Only a doctor may post it (403 otherwise), always as a `staff_entry` (imports are rejected by the contract), and `encounter_id` must be an encounter of this patient: unknown gives 404 `not_found`, another patient's gives 422 `wrong_encounter`. A retired encounter still accepts it, like other staff entries. It starts no compile job and changes no stage or work item. A second item for the same encounter is accepted; both stay on the timeline and the newest is the current diagnosis. Re-posting the same `item_id` and body is idempotent (201, same result); a different body for that id is 409 `id_conflict`.
- Who may post an item depends on `source.kind`:

| Source | Who | Notes |
|---|---|---|
| `staff_entry` | `add_item:staff_entry`: all staff | New-order `MedicationList` needs `enter_new_order` (doctor). Clinical staff can record an `AllergyHistory` or `HomeMedicationReview`. An `EncounterDiagnosis` needs `record_diagnosis` (doctor). |
| `voice_agent` | nobody here | 422 `use_voice_finalize`; the Voice Agent saves its `ClinicalText` with `POST /internal/voice/sessions/{session_id}/finalize` (`add_item:voice_agent`, scope `items:voice`) |
| `human_checkpoint` | nobody | 422 `bad_source`; ConfirmedResults come only from a decision |
| `mimic_*`, `ct_rate`, `brats`, `hospital`, `synthetic` | `add_item:import`: admin | Keep their own `available_at` |

- Checks run in this order: path and body patient match (422 `wrong_patient`), permission (403), patient exists (404), repost (201 or 409), file reference (422 `unknown_file`).
- Each new item writes an `item_added` event. Intake text and vitals start T1, lab and image items start T2, and a new doctor order starts T3. A staff-reviewed home list also refreshes T3 when there are orders for that encounter. The compile job is saved with the item, and the runtime runs the graph in the background. Watch for its `graph_compiled` event using the returned `graph_id`. The id is `null` when the item starts no graph. A repost returns the same id.
- The graph's Snapshot is cut at the item's `available_at`: anything posted later is never in it, even an import with an earlier `available_at`.
- The contract checks the item itself: `data_policy` must be explicit for staff entries, MIMIC and hospital items are always `local_only`, and so on (see the root README, "Rules the types enforce").

```bash
curl -s "$B/patients/p-demo-001/timeline?until=2026-11-12T10:00:00%2B07:00" -H "$A" | jq '.[].item_id'

# Writes a new item (append-only; it can't be removed). Pick a new item_id each time.
curl -s $B/patients/p-demo-001/items -H "$A" -H 'content-type: application/json' -d '{
  "item_id": "it-vitals-example-1", "patient_id": "p-demo-001", "data_type": "Vitals",
  "available_at": "2026-11-18T09:00:00+07:00", "source": {"kind": "staff_entry"},
  "data_policy": "external_allowed", "heart_rate": 88, "spo2": 97}'
# 201 {"item_id":"it-vitals-example-1","graph_id":"g-3f0c..."}
```

### Files

| Method and path | Who | Body → response | Codes |
|---|---|---|---|
| `POST /patients/{patient_id}/files` | `upload_file`: all staff | multipart field `file` → `FileRef` | 201, 404, 413, 415 |
| `GET /patients/{patient_id}/files/{sha256}` | `read_patient`: all staff | → the bytes | 200, 304, 404, 502 |

- **Allowed upload types:** `image/png`, `image/jpeg`, `application/dicom`, `application/gzip` and `application/x-gzip` (NIfTI `.nii.gz`), `audio/wav`, `audio/x-wav`, `audio/wave`, `audio/mpeg`, `audio/ogg`, `audio/webm`, `application/octet-stream`. Parameters such as `;codecs=opus` are ignored. A part with no content type counts as `application/octet-stream`. Anything else is 415.
- **Size limit:** `MEDX_MAX_UPLOAD_MB`, default 512 MB; larger is 413.
- Upload first, then put the returned `FileRef` in the item (`CXRImage.file` and so on). The same bytes for the same patient return the same `FileRef`.
- **Download** streams the bytes through the backend; there are no presigned storage URLs. Headers: `Content-Type` (the stored type, or `application/octet-stream`), `ETag: "<sha256>"`, `Cache-Control: private, max-age=3600`, `Content-Disposition: inline`, `X-Content-Type-Options: nosniff`.
- Send `If-None-Match` with the ETag to get 304 without a body. A file is found only under the patient it was uploaded for; otherwise 404.
- For an `<img>` tag, fetch the bytes with the header and use a blob URL, since tokens never go in URLs.

```bash
SHA=$(curl -s $B/patients/p-demo-001/timeline -H "$A" | jq -r '.[] | select(.data_type=="CXRImage") | .file.sha256')
curl -s -o cxr.png -D - $B/patients/p-demo-001/files/$SHA -H "$A"               # 200, ETag: "<sha256>"
curl -s -o /dev/null -w '%{http_code}\n' $B/patients/p-demo-001/files/$SHA \
  -H "$A" -H "If-None-Match: \"$SHA\""                                          # 304

# Writes a file to storage (kept; re-uploading the same bytes is a no-op).
curl -s $B/patients/p-demo-001/files -H "$A" -F 'file=@example.png;type=image/png'
# 201 {"uri":"s3://medx-files/patients/p-demo-001/<sha256>","content_type":"image/png","sha256":"<sha256>","size_bytes":347}
```

### Graphs and Snapshots

| Method and path | Who | Body → response | Codes |
|---|---|---|---|
| `GET /patients/{patient_id}/graphs` | `read_patient` | → `list[GraphSummary]`, oldest first | 200, 404 |
| `GET /graphs/{graph_id}` | `read_patient` | → `GraphDetail` | 200, 404 |
| `GET /graphs/{graph_id}/snapshot` | `read_patient` | → `Snapshot` | 200, 404 |
| `POST /graphs/{graph_id}/regenerate` | `regenerate`: all staff | `RegenerateRequest` → `GraphSummary` | 201, 404, 422 `regenerate_invalid` |

- `GraphDetail` has the `CaseGraph`, its status, every `NodeRun` (in graph node order) and the node outputs. Staff edits are not in it; they are in the checkpoint's ConfirmedResult.
- The Snapshot is exactly what the graph was built from, for Replay and audit.
- The Case Graph runtime creates live graphs when a saved item starts a stage (see [Patients and items](#patients-and-items)). The demo seed adds `g-demo-t1`, and Regenerate adds experiment graphs.

```bash
curl -s $B/patients/p-demo-001/graphs -H "$A"
curl -s $B/graphs/g-demo-t1 -H "$A" | jq '{status, runs: [.node_runs[] | {node_id, status}]}'
curl -s $B/graphs/g-demo-t1/snapshot -H "$A" | jq '.items | length'
```

### Checkpoints and confirmations

| Method and path | Who | Body → response | Codes |
|---|---|---|---|
| `GET /checkpoints?patient_id=&status=` | `read_patient` | → `list[Checkpoint]`, oldest first | 200 |
| `POST /checkpoints/{checkpoint_id}/decision` | `decide_checkpoint` (nurse, doctor, pharmacist) **and** the checkpoint's `reviewer_role` | `DecisionRequest` → `ConfirmedResult` | 201, 403, 404, 409, 422 |
| `GET /patients/{patient_id}/confirmations` | `read_patient` | → `list[ConfirmedResult]` by `available_at` | 200, 404 |

- `status` is `waiting` (default) or `decided`. Without `patient_id` you get every patient's checkpoints.
- A newer T3 job for the encounter retires its older pending pharmacist checkpoints. Decided reviews remain in the timeline.
- A checkpoint id is `{graph_id}:{node_id}`, e.g. `g-demo-t1:nurse_check`.
- A checkpoint's `outputs` are every output that reaches it along an edge, Red-flag `Alerts` included. `alerts` repeats the alerts on their own.
- **Decision rules (C1):** exactly one review per output shown (422 `reviews_mismatch`). `confirm` and `reject` have no `edited_output`. `edit` sends a copy with a new `output_id`, the same `output_type` and the same `graph_id` and `node_id`; an Alerts output cannot be edited (422 `bad_edit`), and a DepartmentSuggestion's `department` must be a `ReferralDepartment` code to be confirmed or edited, because it becomes the handoff department (422 `bad_edit`; the nurse edits it to a valid department; 409 `id_conflict` if the id exists). The server stores the edit as `edit-` + that `output_id` (unchanged if it already starts with `edit-`), so a staff edit can never take an id a node will generate (`o-...`); the ConfirmedResult's `final_output` has the stored id. `GET /patients/{patient_id}/confirmations` lists live decisions only; decisions on experiment graphs are left out. Admins can't decide (403 `forbidden`); the wrong clinical role gets 403 `wrong_reviewer`.
- A decision saves a `ConfirmedResult` item, marks the checkpoint run done (the graph `completed` when every run is finished), and writes `item_added` and `checkpoint_decided` events. It does **not** trigger a compile (C4).

```bash
curl -s "$B/checkpoints?patient_id=p-demo-001" -H "$A" \
  | jq '.[] | {checkpoint_id, reviewer_role, outputs: [.outputs[] | {output_id, output_type}]}'

# Writes a ConfirmedResult and uses up the demo checkpoint (it can't be decided again).
curl -s $B/checkpoints/g-demo-t1:nurse_check/decision -H "$A" -H 'content-type: application/json' -d '{
  "reviews": [
    {"output_id": "o-t1-alerts",  "decision": "confirm"},
    {"output_id": "o-t1-summary", "decision": "confirm"},
    {"output_id": "o-t1-dept",    "decision": "reject"}],
  "comment": "Example only"}'
```

To try the rules without writing anything, leave a review out: the answer is 422 `reviews_mismatch`.

### Queue

| Method and path | Who | Body → response | Codes |
|---|---|---|---|
| `GET /queue?role=` | `read_patient` | → `list[QueueEntry]` | 200 |

- `role` defaults to the caller's role. Any staff member may ask for any role.
- The queue summarizes each patient's current encounter. For managed encounters, staff see their own role's unassigned work and work assigned to them. Admins can filter by role and see assigned work for that role. The admin summary uses the earliest actionable stage, or the earliest blocked stage when no action is ready. Earlier managed work is available through `GET /work-items`. For unmanaged encounters, the stage advances after the last decided checkpoint (T1 if none), and the legacy role filter remains available.
- Sorted by critical alerts (most first), then oldest `updated_at`.

```bash
curl -s $B/queue -H "$A" | jq '.[] | {patient: .patient.patient_id, stage, waiting_for, pending_checkpoints}'
```

### Live events (SSE)

| Method and path | Who | Response | Codes |
|---|---|---|---|
| `GET /events?patient_id=` | `read_events`: all staff (no service tokens) | `text/event-stream` of `Event` | 200, 401, 403, 404, 422 |

The stream only says *what changed*. On each event, re-fetch the resource it points to. Event types and their fields are in [events.md](events.md).

**Wire format.** The first message has the starting id and the retry delay, but no event:

```text
: connected
retry: 3000
id: 4

id: 5
event: voice_session_updated
data: {"type":"voice_session_updated","patient_id":"p-demo-001","graph_id":null,"node_id":null,"item_id":null,"session_id":"vs-0123456789ab","at":"2026-11-18T03:10:24.688175Z"}

: heartbeat
```

- Each event is `id` (an increasing integer), `event` (the `EventType`) and `data` (the `Event` as one line of JSON).
- Lines starting with `:` are comments. `: heartbeat` comes after 15 s with nothing else sent.
- Without `Last-Event-ID` the stream starts with events committed after it opened. Send the last `id` you received as `Last-Event-ID` to get the missed events first. Remember the opening `id` too: it lets a client that reconnects before any event arrived resume from the right place. An id newer than any stored event counts as "now".
- `patient_id` limits the stream to one patient (404 if unknown). A negative or non-integer `Last-Event-ID` is 422.
- **The stream ends at token expiry** (`exp` plus 30 s) or when the user is deactivated, with a final `: login ended` comment. Log in again and reconnect with `Last-Event-ID`.
- **Auth is header only.** Browser `EventSource` can't send headers, so use a fetch-based client, for example `@microsoft/fetch-event-source`:

```ts
import { fetchEventSource } from "@microsoft/fetch-event-source";

await fetchEventSource(`${API}/events?patient_id=p-demo-001`, {
  headers: { Authorization: `Bearer ${token}` },     // keep lastEventId across your own reconnects
  onmessage(msg) {
    if (!msg.event) return;                           // the opening message has an id but no event
    const event = JSON.parse(msg.data);               // an Event; re-fetch what it points to
  },
});
```

```bash
curl -N $B/events -H "$A"                          # Ctrl-C to stop
curl -N $B/events -H "$A" -H 'Last-Event-ID: 0'    # replay everything first
```

### Voice sessions (DESIGN.md C7)

| Method and path | Who | Body → response | Codes |
|---|---|---|---|
| `POST /voice/sessions` | `use_voice_session`: all staff | `VoiceSessionRequest` → `VoiceSession` | 201, 404, 409, 422 |
| `GET /voice/sessions?patient_id=` | `use_voice_session` | → `list[VoiceSession]`, newest first | 200, 404 |
| `GET /voice/sessions/{session_id}` | `use_voice_session` | → `VoiceSession` | 200, 404 |

**Lifecycle.** Staff create a session; the Voice Agent worker claims it and moves it on with the internal endpoints:

```text
POST /voice/sessions (+ LiveKit dispatch, from the outbox)
        │
        ▼
     active ──worker "extracting"──► extracting ──worker finalize (ClinicalText)──► completed
        │                                │
        ├──worker finalize (ClinicalText)┼───────────────────────────────────────► completed
        ├──worker fail───────────────────┼──worker fail──────────────────────────► failed
        │                                └──extracting_deadline passed────────────► failed (extracting_timeout)
        └──expires_at passed─────────────────────────────────────────────────────► expired
```

- At most one `active` session per patient. Creating a second gets 409 `active_session_exists`; `detail` names the active one. After a reload, find it with `GET /voice/sessions?patient_id=...`.
- **Token only while active.** While LiveKit dispatch or the worker claim is pending, the active session has `token: null`. Read it again on `voice_session_updated` or poll by ID. Once dispatch succeeds and the worker claims the session, each read of the active session returns a fresh join token for the caller, valid until `expires_at`. Terminal dispatch failure closes the session with `error: livekit_dispatch_failed`. If no worker claims an accepted dispatch within 90 seconds, the session fails with `error: voice_worker_unavailable` and staff can start a new session. Each mint writes a usage row. Tokens are never stored. Other statuses have `token: null`.
- **Speaker and observers.** The staff member who created the session gets the identity `speaker-<session_id>`, which may publish a microphone (`canPublishSources: ["microphone"]`) and data: the patient talks (or types) on that device. Everyone else gets a subscribe-only token with their own `observer-<user_id>-...` identity. A second tab of the creator takes the speaker's place.
- **Data policy.** Each session stores `local_only` unless the patient has the internal `external_speech_ok` flag, `MEDX_VOICE_EXTERNAL_SPEECH=true` and `MEDX_ENVIRONMENT` is `dev` or `staging` (the setting is refused anywhere else at startup). The flag isn't in the contract. Only the seed (on its role-play patient `p-demo-001`) and the admin CLI's `allow-external-speech` set it. The contract's `synthetic` label doesn't count, because `POST /patients` puts it on every patient. The worker reads the policy from the internal GET; the dashboard response doesn't show it.
- A session lasts `MEDX_VOICE_SESSION_TTL_MINUTES`, default 15. `extracting` lasts `MEDX_VOICE_EXTRACTING_SECONDS`, default 120, then the session fails with `error: "extracting_timeout"`. The runtime's sweep applies both every few seconds, and a request that reads or touches the session applies them first.
- `server_url` is `MEDX_LIVEKIT_URL`, the address the browser uses. The backend calls LiveKit's server API at `MEDX_LIVEKIT_INTERNAL_URL` when it is set (inside compose, e.g. `http://livekit:7880`), else at `MEDX_LIVEKIT_URL`.
- **local_only and LiveKit.** For a `local_only` session, both of those URLs must be on `MEDX_VOICE_LOCAL_ONLY_ALLOWLIST` (the list the voice worker checks too). Otherwise creating or reading the session is 409 `livekit_not_allowlisted` and no dispatch is sent. Without LiveKit (fake dev tokens) this check doesn't apply.
- **Encounter.** The session keeps the patient's `encounter_id` at creation. The intake is saved in that encounter, so it compiles into the same graph as the visit's vitals.
- Without the `MEDX_LIVEKIT_*` settings (dev only), `server_url` is `ws://localhost:7880`, the token is an obviously fake `dev-fake-token...` string, and no agent is dispatched.
- A `completed` session points to the saved ClinicalText (`result_item_id`); a `failed` one has `error`.
- Every status change writes a `voice_session_updated` event, an audit entry and a usage row. Every end (completed, failed, expired) also asks LiveKit to delete the room, so the call ends.

```bash
# Writes a session (it stays in the database and expires after 15 minutes).
curl -s $B/voice/sessions -H "$A" -H 'content-type: application/json' \
  -d '{"patient_id":"p-demo-001","mode":"cascade","language":"th"}'
# 201 {"session_id":"vs-...","status":"active","server_url":"ws://localhost:7880","token":"dev-fake-token...", ...}
# Again within 15 minutes:
# 409 {"detail":"patient 'p-demo-001' already has an active voice session 'vs-...'","code":"active_session_exists"}
curl -s "$B/voice/sessions?patient_id=p-demo-001" -H "$A" | jq '.[] | {session_id, status}'
```

**For the Voice Agent worker** (service `voice_agent`, both scopes), see [the internal endpoints](#voice-agent-worker):
1. Read the session (`GET /internal/voice/sessions/{session_id}`) and refuse a dispatch for a session that isn't `active`.
2. Claim it with your `worker_id`; keep the `generation`.
3. `extracting`, then finalize with the `ClinicalText`, or fail with a code. Each carries the `generation`.

### Health

| Method and path | Who | Response |
|---|---|---|
| `GET /health` | anyone | `{"status":"ok","version":...,"contract_version":...}`; doesn't touch Postgres or storage |
| `GET /health/ready` | anyone | `{"status":"ok"|"degraded","checks":{"database":...,"storage":...}}`; 503 when either is down |

Health is not in the contract.

## Internal endpoints

These are **not part of the contract** and are left out of the OpenAPI document. They may change without a contract version. Don't build the dashboard on them.

### Voice Agent worker

Called by the Voice Agent worker (S1-R33) with a service token that has `voice_sessions:write`; finalize also needs `items:voice`. Staff tokens get 403 `service_only`. Unknown body fields are 422. Models are in `api/voice.py`.

| Method and path | Body → response | Codes |
|---|---|---|
| `GET /internal/voice/sessions/{session_id}` | → `{session_id, patient_id, status, data_policy, expires_at, room, speaker_identity, generation, extracting_deadline, language, mode, encounter_id}`, never a token | 200, 404 |
| `POST /internal/voice/sessions/{session_id}/claim` | `{worker_id}` → `{generation}` | 200, 404, 409 `session_not_active`, 409 `already_claimed` |
| `POST /internal/voice/sessions/{session_id}/status` | `{status: "extracting" \| "failed", generation, error? or code?, usage?}` → `VoiceSession` | 200, 404, 409, 422 |
| `POST /internal/voice/sessions/{session_id}/fail` | `{generation, code, usage?}` → `VoiceSession` | 200, 404, 409, 422 |
| `POST /internal/voice/sessions/{session_id}/finalize` | `{generation, item, usage?}` → `{session_id, status, item_id, result_item_id, graph_id}` (`result_item_id` = `item_id`) | 200, 403, 404, 409, 422 |

- **Claim.** Only an `active`, unexpired session. The first claim sets `generation` to 1 and keeps `worker_id` and the claiming service account for the rest of the session: the same `worker_id` from the same account gets the same generation again, anyone else gets 409 `already_claimed`. There is no takeover; a dead worker's session expires or times out.
- **Generation.** `status`, `fail` and `finalize` must come from the service account that claimed the session and carry the claim's `generation`; otherwise 409 `stale_generation`.
- **status.** `active` → `extracting` (sets `extracting_deadline`), or `active`/`extracting` → `failed` with `error` (1–2000 characters) or `code` (a short code, stored as `error`). `completed` is refused (422): use finalize.
- **fail.** Like status `failed`; `code` (`^[a-z][a-z0-9_]{0,63}$`) becomes the session's `error`.
- **finalize.** From `active` or `extracting` (the worker may skip `extracting`). `item` is the intake `ClinicalText`: same patient as the session (422 `wrong_patient`), `source` `{"kind": "voice_agent", "record_id": "<session_id>"}` (422 `wrong_session`), `data_policy` at least the session's (422 `policy_too_open`; set it explicitly, because a voice_agent item would otherwise default to `external_allowed`), and `encounter_id` the session's or none (422 `wrong_encounter`); the session's is stamped on the saved item. In one transaction, under the patient's lock: the item is saved with the server's `available_at`, its compile job and `item_added` event, and the session is completed with its audit entry, usage row, event and room deletion. `graph_id` is as in `ItemCreated`.
- `usage` (optional on status, fail and finalize): `audio_seconds`, `asr_seconds`, `llm_tokens_in`, `llm_tokens_out`, `tts_characters`, `asr_model`, `llm_model`, `tts_model`.
- Any change to a session past `expires_at` or `extracting_deadline` first closes it (expired, or failed `extracting_timeout`); that is kept, and the request gets 409. The time is read once the request holds the session's lock (and, for finalize, the patient's), so a request that waited on a lock past a deadline is refused too.

```bash
# VOICE_TOKEN is the mxs_ token from create-service.
curl -s $B/internal/voice/sessions/vs-0123456789ab/claim -H "Authorization: Bearer $VOICE_TOKEN" \
  -H 'content-type: application/json' -d '{"worker_id":"voice-1:job-42"}'
# {"generation":1}
curl -s $B/internal/voice/sessions/vs-0123456789ab/status -H "Authorization: Bearer $VOICE_TOKEN" \
  -H 'content-type: application/json' -d '{"status":"extracting","generation":1,"usage":{"audio_seconds":95.5}}'
```

**Dispatch and room deletion** (no endpoint). Creating a session writes a `dispatch` row to `voice_outbox` in the same transaction; every end writes a `delete_room` row. The runtime's voice loop sends them with LiveKit's Twirp API: `AgentDispatchService/CreateDispatch` (agent `MEDX_VOICE_AGENT_NAME`, default `medx-intake`, room `medx-voice-<session_id>`, metadata exactly `{"session_id": "..."}`) and `RoomService/DeleteRoom`. The calls go to `MEDX_LIVEKIT_INTERNAL_URL`, or `MEDX_LIVEKIT_URL` when it is unset. Each row keeps one `request_id` across retries; before a retry the loop checks `ListDispatch`, so a lost answer doesn't make a second dispatch. A room that doesn't exist yet (Twirp `not_found`: the earlier try failed before LiveKit made it) has no dispatch, so the retry sends; authentication and permission failures terminate immediately. Transient failures back off (5 s doubling, up to 5 minutes) and stop after 8 tries. Terminal dispatch failures close the active session in the same transaction as the outbox update. A dispatch for a session that is no longer active is `skipped`, and so is every row when LiveKit isn't configured.

### `GET /internal/voice/usage`

Admins only (`read_voice_usage`). Query: `since` (inclusive), `until` (exclusive), `patient_id`, `limit` (1–10000, default 1000). Returns `{rows, totals}`: rows newest first, totals over every matching row (`rows`, `sessions`, `events` per kind `minted`/`extracting`/`completed`/`failed`/`expired`, and the summed numbers). For S2-R46.

### `GET /internal/audit`

Admins only (`read_audit`). Query: `patient_id`, `actor` (a user or service id), `action` (e.g. `item_added`, `checkpoint_decided`, `login_failed`), `since` (inclusive), `until` (exclusive), `before`, `limit` (1–500, default 100). Returns `{entries, next_before}`, newest first. For the next page pass `next_before` as `before`, until it is `null`. Reads are not audited. For S2-R45.

```bash
ADMIN=$(curl -s $B/auth/login -H 'content-type: application/json' \
  -d '{"username":"admin-demo","password":"medx-demo"}' | jq -r .access_token)
curl -s "$B/internal/audit?patient_id=p-demo-001&limit=5" -H "Authorization: Bearer $ADMIN"
```

## Open implementation and verification work

| What | State | Task (owner) |
|---|---|---|
| Own-model image Readers | The CXR specialist can return Findings. The model's native image path and the CT/MRI Reader are unsupported | S1-R74 follow-up (Nui, Wan) |
| Pharma Agent evaluation | The T3 checkpoint receives [TMT reconciliation findings](../tmt-reconciliation.md). Pharmacist validation is pending | S1-R38 |
| Replay | No endpoint. `GET /graphs/{graph_id}/snapshot` already returns what a Replay needs as input | S1-R68 (Nui), S2-R45 |
| Live voice intake | The backend and worker implement dispatch, claim, status and finalize. A local room and dispatch smoke test passed. A full microphone-to-T1 visit with live Providers remains to verify | S1-R33 (Wan, Nano) |
| Pagination | List endpoints return everything; see [mapping.md](mapping.md#lists-that-will-need-pagination) | contract change, later |

## Open questions

Places where the code and the contract disagree, or where a choice is still open. (Contract 1.1.0 lists the login 401/429, download 502 and the three decision 409 codes, and no longer says `data_policy` is checked per role. Contract 1.1.1 lists Regenerate's 201 / 422.)

1. **The Voice Agent service can't upload audio.** `audio/webm` is allowed for Voice Agent recordings (`storage.py`), but `POST /patients/{patient_id}/files` is staff only, and no service scope allows uploads. A browser can upload a recording with the staff token; if the worker should store recordings itself, it needs a scope.
2. **Voice token reads write usage.** The default `GET /voice/sessions` and `GET /voice/sessions/{session_id}` mint when joinable. Read with `include_token=false` to see `joinable` and `status` without minting. The staff dashboard requests a token when joining.
3. **Compile failures have no event.** A compile job that fails (CompileError) is kept with its reasons in `compile_jobs.error` and an audit entry `compile_failed`, but the contract has no event type for it, so the dashboard isn't pushed the failure. It can look the `graph_id` from `ItemCreated` up: `GET /graphs/{graph_id}` answers 404 `compile_failed` with the reasons (or `graph_pending` while it waits).
