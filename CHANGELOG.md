# Changelog

## Contract 1.15.0

- `PatientCreate.display_name` must be 1 to 200 characters after trimming. Longer names used to fail with 500 at the database; empty names were accepted.
- `POST /patients/{id}/items` refuses a `ClinicalText` whose text is empty after trimming, contains a NUL character (`\u0000`, which Postgres JSONB cannot store) or is over 20000 characters (422 `bad_text`). An empty text made the model guess a department; a very long one broke model reading for the whole encounter. The type itself is unchanged, so texts stored before this still load.
- `POST /medications/allergy-check` (`DraftAllergyCheckRequest`, `DraftAllergyCheck`): the prescriber's draft is checked against the recorded allergens with the same TMT allergy rules pharmacy screening uses, so a conflict shows before the batch is saved. Nothing is stored.
- These are tighter limits on existing fields, so items saved with valid values keep their hashes. Over-limit or empty values now get 422.
- Backend, no contract change: a checkpoint `edit` of an Alerts output is refused (422 `bad_edit`); `confirm` of a DepartmentSuggestion whose department is not a `ReferralDepartment` is refused (422 `bad_edit`); `call_patient` and `hand_over` on a finished dispense return 409 `already_dispensed`; a hand-over checklist with a repeated item returns 422 `checklist_incomplete`.

## Contract 1.14.0

- `AllergyHistory` takes an optional `allergy_details` list of `AllergyDetail` (`allergen`, optional `reaction`, optional `severity`). `severity` is the new `AllergySeverity` enum: mild, moderate, severe, life_threatening, unknown. Each detail must name an allergen from `allergens`, at most once. Items saved without it keep their hashes.
- Pharmacist dispense and handover: `WorkKind.DISPENSE`, the `call_patient` and `hand_over` workflow commands (`CallPatient`, `HandOver`, `Recipient`), and the six-item `DispenseCheck` double-check list (`DISPENSE_CHECKLIST`). `EncounterActionView` takes optional `received_by`, `receiver_name` and `checklist`. A dispense is tied to the signed pharmacy review's order IDs and Snapshot hash.
- `produces()` takes an optional keyword `params`. A `reader_cxr` node with an `own_model` Provider whose params carry `image_input: true` (`IMAGE_INPUT_PARAM`, `takes_images()`) produces `Findings`; every other own model still produces `ImageTokens`. `check_graph()` passes the Provider's params.

## Contract 1.13.0

- `IntakeFields` takes an optional `asr_corrections` list of `AsrCorrection` (`turn`, `heard`, `term`): misheard medicine names the Voice Agent corrected before extraction. A value built on one is a suggestion for staff to confirm, not the patient's exact words. The saved transcript and utterances stay as the ASR heard them.
- The list is left out of the JSON when empty, so intake items saved before 1.13.0 keep their hashes.

## Contract 1.12.0

- `Vitals` takes optional `supplemental_oxygen` and `consciousness` (ACVPU), the two NEWS2 inputs it lacked.
- `Alerts` takes an optional `early_warning` (NEWS2, SpO2 scale 1) with a per-parameter breakdown. With parameters missing, the score is a lower bound and `complete` is false.
- New data item `EncounterDiagnosis`: the doctor's diagnosis for an encounter (free text, optional ICD-10, exactly one primary). It is a `staff_entry` record, and `recorded_by` names the doctor. A newer one replaces it and older ones stay. No Case Graph node reads it.
- The new optional fields are left out of the JSON when absent, so items and outputs saved before 1.12.0 keep their hashes. This needs Pydantic 2.12 or later (`Field(exclude_if=...)`), now the declared minimum.

## Contract 1.11.0

- `GET /work-items` takes optional `status` (repeatable), `updated_since` and `limit` filters, so the dashboard can list finished work without a patient ID. Without `status` it still returns open and blocked work.

## Contract 1.10.0

- `GET /staff` lists staff accounts (`User`: ID, display name, role), including inactive ones, so the dashboard can show who acted on a record instead of a user ID.

## Contract 1.9.0

- Nurses can refer an encounter to a department through a staff action during intake. The action records the chosen department and current T1 basis. Workflow reads expose the accepted handoff for the current basis.

## Contract 1.8.0

- Graph summaries expose the encounter ID and experiment status for read-only historical browsing. Workflow reads identify every live graph that used each alert output, including cache hits.
- Staff can condition a medication assessment on the latest record for that visit. Lab entry can use the server receipt time for results without a documented report time.
- Voice reads can return readiness and status without minting a room token.

## Contract 1.7.0

- Add managed encounter creation and history, encounter workflow and worklist reads, and typed
  actions for no-medication completion, prescription holds, pharmacy review and stage retry.
- Add encounter-bound Thai Cascade voice sessions and an opt-in workflow update notification
  on the existing event stream.
- Require an accepted department decision for managed handoff, publish actionable checkpoint work
  with the event, and separate encounter-opening and work action command IDs.

## Contract 1.6.0

- The Red-flag Node accepts ClinicalText. The Compiler gives it the encounter's chief complaint and
  intake conversation, so `rules:redflag synthetic-0.2` can raise symptom Alerts from what the patient said
  (chest pain, stroke signs, severe breathing difficulty, loss of consciousness, seizure, severe bleeding,
  airway swelling, suicidal thoughts) and a shock index Alert (heart rate / systolic BP >= 1.0). The rules
  read the saved text only, never a model's extraction. They are synthetic and need the clinical advisor's
  review (proposal D16). No payload field changed.
- A new allergy history refreshes the live pharmacy review (T3) the same way a revised home list does.

## Contract 1.5.0

- A staff-reviewed home list records current use and whether the encounter's care plan expects an order.
- T3 checks new orders against confirmed current home medicines and flags missing expected orders. Saving a revised home list refreshes the live pharmacy review.

## Contract 1.4.0

- The medication screening API and T3 report include local DDInter public CSV findings alongside FEST when the index is installed.
- Clinical staff can record an assessed medication allergy history. T3 checks exact TMT ingredient overlap and reports unknown or conflicting evidence.

## Contract 1.3.0

- Staff can search active TMT formulations and screen selected medication pairs against FEST.
- Medication entries can preserve the catalogue release, label strength and dosage form.
- T3 can return a structured FEST report with the matched reference release, rules and pair coverage.

## Contract 1.2.0

- Medication issues can report `not_checked` for gaps in review coverage. Existing issue types remain readable.
- A new-order medication list can replace an earlier list in the same encounter through `supersedes_item_id`.
  Lists without a replacement link retain their previous serialized form.

## Repository changes, 12–18 Nov 2026

Changes outside the contract from the first weeks (CI, backend, docs). Contract changes are listed under their own versions.

- CI on GitHub Actions: ruff, pytest, and a check that `schemas/` matches the code.
- `schemas/node-library.json` now lists `accepts` / `produces` / `providers` in sorted order, so the export is the same on every run.
- `.gitignore` blocks data and secret files.
- `docs/decisions/stack.md`: library picks for every layer, how the Case Graph runs, and the repo layout.
- `backend/` (medx-backend 0.1.0):
  - FastAPI app with settings, async SQLAlchemy, Alembic and an S3 client;
  - `/health` and `/health/ready`;
  - tables and the first migration; data items, outputs, checkpoint decisions and the audit log are append-only in Postgres (S1-R58);
  - demo seed: four staff users, the synthetic demo patient and the T1 graph (S1-R59);
  - login with seeded users and role checks (S1-R61);
  - auth hardening (S1-R61):
    - one permission table (`permissions.py`) for every role and scope rule;
    - a test that every route except `/health*` and `/auth/login` answers 401 without a token;
    - login tokens carry and check `iss` (`medx-backend`) and `aud` (`medx-dashboard`), with 30 s leeway;
    - service accounts for the Voice Agent and the Case Graph Compiler/Executor: `mxs_` tokens stored as sha256, scopes, a second migration (`service_accounts`, `data_items.author_service_id`);
    - a Voice Agent service with scope `items:voice` can post `voice_agent` ClinicalText items; staff can't;
    - admin CLI `python -m medx_backend.admin` for users and service accounts;
    - rule changes: admins can no longer post `voice_agent` items, enter new orders as staff entries, or decide checkpoints;
  - patients, timeline, data items, file upload and the work queue (S1-R62);
  - graphs, Snapshots, checkpoint decisions and the confirmation log (S1-R64);
  - Regenerate and voice sessions return 501 for now;
  - file download and upload types (S1-R60):
    - `GET /patients/{id}/files/{sha256}` streams the bytes from S3 through the backend, with `ETag` (the sha256), `If-None-Match` → 304, `Content-Disposition: inline`, a private `Cache-Control` and `nosniff`;
    - uploads accept PNG, JPEG, DICOM, NIfTI, WAV/MPEG/Ogg/WebM audio and `application/octet-stream`; anything else is 415;
  - live events (S1-R63):
    - an append-only `events` table (third migration) written in the same transaction as the change: `item_added` for new items and for the ConfirmedResult of a decision, and `checkpoint_decided`;
    - `events.py` has one function per event type, for the Case Graph Executor and voice sessions to call later;
    - an insert trigger sends `NOTIFY medx_events`; one LISTEN connection per process wakes every stream;
    - `GET /events` streams Server-Sent Events with `id`, a heartbeat every 15 s, `Last-Event-ID` replay and an optional `patient_id` filter;
  - a compile trigger hook (`compile_trigger.py`, default does nothing) that `add_item` calls after commit, for the Compiler (S1-R65) to plug in;
  - CI runs the backend tests against Postgres and SeaweedFS.
- `gateway/` (medx-gateway 0.1.0, PoC for S1-R70 to R72): provider registry for the team's vLLM endpoints, data-policy guard, JSONL call log, model nodes run with the `model_io` schemas and checked with `check_output`. CI runs its tests.
- `docker-compose.yml` with Postgres 16, SeaweedFS (S3 storage) and the backend (S1-R55); CI also builds the backend image.
- `AGENTS.md`: how the team works, for agents and people.

## 1.1.1 (20 Nov 2026)

Fixes only; nothing is added, renamed or removed.

- `check_graph()` allows a Red-flag node with no input. Red-flag is mandatory and always runs; with no
  vitals it raises a coverage Alert. A graph with no vitals and no intake (e.g. T3 on a new order alone)
  used to fail with "red_flag: has no input", and the Compiler wired model Readers into Red-flag only to
  avoid that. Every other node still needs an input.
- `POST /graphs/{graph_id}/regenerate` documents what the Backend returns: 201 `GraphSummary` or 422
  `regenerate_invalid`, not 501.

## 1.1.0 (17 Nov 2026)

Additions only; nothing is renamed or removed.

- New endpoint `GET /patients/{patient_id}/files/{sha256}`: download an uploaded file (S1-R60).
- `POST /patients/{patient_id}/files` documents its allowed content types, 413 and 415.
- `GET /events` documents the `id:` line, heartbeat comments, the optional `Last-Event-ID` header and bearer-header auth (S1-R63).
- Documents error responses the Backend already returns: login 401 and 429 (with `Retry-After`), file download 502, Regenerate 501 until S1-R68, and the three 409 codes of a checkpoint decision.
- `POST /patients/{patient_id}/items` now says the source kind is checked against the caller's role or scope, and `data_policy` follows the type's rules (C9). It used to say both were checked against permissions, which the Backend never did for `data_policy`.

## 1.0.0 (12 Nov 2026)

First frozen version.

- **R52:** data items, node outputs, Node Library, Snapshot, Case Graph and `check_graph()`.
- **R53:** OpenAPI spec (`schemas/openapi.json`).
- **R24:** model I/O (`model_io.py`, `schemas/model/`).
- Design decisions C1–C12 (DESIGN.md).
- Three rounds of Codex review; fixes are listed in the README.
