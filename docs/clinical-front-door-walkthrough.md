# Clinical Front Door walkthrough

This synthetic visit follows a patient who reports coughing for three days. It shows what staff enter, what the backend does with each save, and where a model is called. Screen actions describe a staff client using the API. The trace is from the merged backend at `a8bbae0` on 23 Nov 2026.

## Current staff workflow

Staff open a managed visit through `POST /patients/{patient_id}/encounters` and follow assigned work through `GET /work-items`. Each save names the encounter. The nurse can select a department manually from the intake, or confirm or edit a T1 department suggestion. Both paths leave a durable handoff for the doctor. At T2 the doctor can add tests, review care, complete the visit without medication, or submit an order. At T3 the pharmacist signs the current screening or returns an exact order batch to its original prescriber. After a signed review, a pharmacist calls the patient and hands over the medicine (T4). Manual referral, completion, hold and sign-off use `POST /encounters/{encounter_id}/actions` with the work ID and revision.

Nurses, doctors and pharmacists can record a fresh allergy assessment and a full home-medication review in an active visit. The editor compares the latest saved record on submit. A current screening remains tied to its frozen Snapshot. Fresh evidence refreshes affected pending T3 reviews. If a decision form is open when its assessment changes, staff must open the new report before submitting.

History shows managed visits with their action ledger and earlier evidence grouped by its recorded encounter ID. Staff can open saved historical decisions and Case Graph Snapshots. An Alembic upgrade from `5c2e8a1f7b90` through both managed-encounter migrations preserved the synthetic clinical items, graphs, Snapshots and checkpoint decision used for the upgrade check.

[Managed API](api/README.md#managed-encounters-and-work-items) · [Staff frontend](../frontend/README.md)

## Historical API trace

## T1 · The nurse opens the visit and takes vitals

The nurse signs in with `POST /auth/login` (`login()`), creates the patient and encounter with `POST /patients` (`create_patient()`), and opens `GET /patients/{id}/timeline` (`timeline()`). The client can subscribe to `GET /events?patient_id={id}` while the visit is open.

The patient says they have had a cough for three days. The nurse saves the complaint through `POST /patients/p-example/items` (`add_item()`). This example uses a synthetic patient and shortened IDs.

```json
{
  "item_id": "item-intake",
  "patient_id": "p-example",
  "encounter_id": "enc-example",
  "data_type": "ClinicalText",
  "kind": "chief_complaint",
  "language": "en",
  "text": "Cough for three days.",
  "available_at": "2026-11-23T14:50:00+07:00",
  "source": {"kind": "staff_entry"},
  "data_policy": "external_allowed"
}
```

The response is `201 {"item_id":"item-intake","graph_id":"g-t1-intake"}`. The API commits the item, `item_added` event and compile job together. The runtime calls `compile_next()` and `compile_graph()` against a Snapshot fixed at the trigger's write sequence, then calls `execute()`.

The Text Reader (`read_text`) can ask a model to extract findings, medications and allergies from the complaint. An illustrative finding is `{"label":"cough","detail":"3 days","evidence":["item-intake"]}`. Without vitals, the executor produces an `Abstention` with `missing_data: ["vital signs (Vitals)"]` before calling Department Reasoning. The intake-only graph still opens a nurse checkpoint.

The nurse measures the patient's vitals and saves a new item with `{"data_type":"Vitals","heart_rate":128,"spo2":91,"sbp":118}` using the same item envelope. That starts a second T1 graph. `run_vitals_labs()` converts the observations to Findings. `run_red_flag()` writes the SpO₂ and heart-rate warnings. The Text Reader can reuse a cached result. The Department Reasoning model receives the Findings and Alerts and drafts a `CaseSummary` and `DepartmentSuggestion` with evidence IDs. The test model returned `internal_medicine`.

The nurse opens `GET /checkpoints?patient_id={id}` (`list_checkpoints()`) and submits one confirm, edit or reject decision per displayed output to `POST /checkpoints/{id}/decision` (`checkpoints.decide()`). The response contains a `ConfirmedResult` with `actor_role: "nurse"`.

```text
item_added(item-intake) → graph_compiled(g-t1-intake)
  → node_updated(…) → checkpoint_waiting(nurse_check)
item_added(item-vitals) → graph_compiled(g-t1-vitals)
  → node_updated(…) → checkpoint_waiting(nurse_check)
nurse submits review → item_added(cr-nurse) → checkpoint_decided(nurse_check)
```

See the [patient routes](../backend/src/medx_backend/api/patients.py), [compile jobs](../backend/src/medx_backend/runtime/jobs.py) and [checkpoint decisions](api/README.md#checkpoints-and-confirmations).

## T2 · The doctor adds a test result and reviews a draft

The doctor opens the timeline and enters a creatinine result of 1.0 mg/dL with its reported time and reference range. The client posts a `LabSeries` through the same items endpoint. The write returns a T2 graph ID. In this trace the Text Reader receives the intake and the same-encounter nurse confirmation. The rules-based lab Reader produces Findings. Care Reasoning receives the available Reader Findings and Alerts. It needs intake, vitals and at least one test type to have reached it. The model drafts a `CaseSummary` and `CareSuggestion` with fields for suggested tests, data to collect and initial care. The doctor opens and decides the doctor checkpoint through the same checkpoint API.

For a chest X-ray, staff first upload bytes with `POST /patients/{id}/files` (`upload_file()`). They then save a `CXRImage` item with the returned `FileRef`. The image item starts T2. A configured CXR specialist can return Findings for Reasoning.

```text
item_added(item-lab) → graph_compiled(g-t2-lab)
  → node_updated(…) → checkpoint_waiting(doctor_check)
doctor submits review → item_added(cr-doctor) → checkpoint_decided(doctor_check)
```

See [graph input selection](../graph/src/medx_graph/compiler.py), [model inputs and outputs](../src/medx_contracts/model_io.py) and the [file API](api/README.md#files).

## T3 · The pharmacist reviews a proposed prescription

In the synthetic case, the patient reports taking TORIO and reports an allergy to clarithromycin. Staff look up TORIO by brand and strength using `GET /medications/catalogue?q=TORIO&strength=10%20mg` (`search_medications()`). They select simvastatin TPU `117279` from TMT release `TMTRF20261116`. Staff save an `AllergyHistory` with `status: "present"` and a `HomeMedicationReview` with TORIO marked `taking`. Each save returns `graph_id: null` while there are no orders. The test doctor then saves a proposed CLARON order (clarithromycin TPU `286084`) as a `MedicationList` with `list_kind: "new_order"`. That save starts T3 directly.

The pharmacist opens `GET /queue?role=pharmacist` (`queue()`) and the waiting checkpoint. `run_pharma()` calls `reconcile()` and the pair-screening rules over the active orders, home review and allergy history. If intake text exists, Text Reader Findings can supply further evidence. This report included:

- `pharma.tmt.allergy_overlap`, citing the order and allergy item.
- A FEST interaction and a DDInter `Major` hit, both for the pair of order and home-med rows.
- No omission for TORIO. A possible omission requires a resolvable medicine that staff mark `expected_order: true` for this encounter.

If staff record a new allergy while the report is waiting, the allergy save creates a fresh T3, as a revised full home review or replacement order does (before 25 Nov 2026 it started nothing and the old report could still be signed). The earlier pending report leaves the worklist and signing it returns `409 stale_pharmacy_review`. The pharmacist's decision on the refreshed report creates a `ConfirmedResult` and completes the graph.

```text
item_added(item-allergy) → item_added(item-home-review) → item_added(item-order)
  → graph_compiled(g-t3-order) → node_updated(…) → checkpoint_waiting(pharmacist_check)
pharmacist submits review → item_added(cr-pharmacist) → checkpoint_decided(pharmacist_check)
```

See [reconciliation and screening](tmt-reconciliation.md), the [catalogue and draft API](../backend/src/medx_backend/api/medications.py) and the [pharmacy rule handler](../graph/src/medx_graph/nodes/pharma.py).

## T4 · The pharmacist dispenses and hands over the medicine

When the pharmacist signs the T3 review, the backend opens a `dispense` work item for pharmacists. Its work ID and revision come from `GET /work-items`. The dispense commands use `POST /encounters/{encounter_id}/actions`, as the other work commands do. Both are pharmacist-only and appear in `available_commands` while the work is open.

- `call_patient` records a call. Its time is the action's `created_at`. The pharmacist sends it again after each call that gets no answer.
- `hand_over` needs at least one earlier call. It sends the six-item double-check (`checklist`): right patient, right medicine, right strength and dose, right quantity, label and directions, and counselling and allergies re-confirmed. It also sends `received_by` (`patient` or `relative`). A relative needs `receiver_name`.

A saved `dispensed` action completes the work item and removes it from the queue. The visit then reads "Dispensed / completed". Both actions copy the reviewed order IDs and Snapshot hash from the signed review and point to it with `related_action_id`. They are refused when the review is no longer current (`stale_prescription`, `newer_review_pending`), after the medicine was already handed over (`already_dispensed`), or when the patient was not called (`patient_not_called`). An incomplete checklist returns 422 `checklist_incomplete`.

```text
pharmacist signs T3 review → dispense work item opened
pharmacist calls patient → patient_called action (work item stays open)
pharmacist hands over → dispensed action → work item completed
```

See the [managed API](api/README.md#managed-encounters-and-work-items) and the [dispense contract](../src/medx_contracts/workflow.py).

## Trace model calls and events

The staff request saves evidence. Inside the runtime, `ModelHandler.__call__()` calls `GatewayModelPort.run_node()`. The Model Gateway prepares a structured request, calls the configured Provider, and validates the reply against the output contract and input IDs. Vitals, labs, Red-flag and T3 reconciliation use the default registry's rules handlers. Red-flag also screens the saved chief complaint and intake conversation for symptom phrases and scores NEWS2 from the newest Vitals item (synthetic-0.5), so a patient who says "เจ็บหน้าอก" moves up the queue before any model finishes.

Fetch `GET /graphs/{graph_id}` to see the Provider and model version in `graph.nodes`, the run status and `gateway_call_ids` in `node_runs`, and the node results in `outputs`. Call IDs refer to entries in `gateway_calls`. A cached result or an executor-generated Abstention can appear without a fresh model call. The event stream carries IDs for changes to re-fetch. It has no dedicated model-call event.

For voice intake, staff call `POST /voice/sessions` (`create_voice_session()`). The worker claims the session, reports `extracting`, and calls `intake.extract()` through the Gateway with the transcript. It calls `POST /internal/voice/sessions/{id}/finalize` (`finalize_session()`) with the resulting `ClinicalText`. The backend commits the intake, T1 job and session completion together. The stream shows `voice_session_updated` on creation and status changes, and `item_added` on finalize.

The walkthrough used Postgres, S3-compatible storage and the installed TMT, FEST and DDInter data. Reader and Reasoning used scripted responses. The focused backend runs exercised event delivery and replay, checkpoints, and the worker finalize API. Live speech, live model inference and clinical validation are separate checks.

See the [event contract](api/events.md), [runtime model bridge](../backend/src/medx_backend/runtime/gateway.py), [Gateway guide](../gateway/README.md) and [voice worker guide](../voice/README.md).
