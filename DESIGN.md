# MedX contract: design and decisions

This explains how the contract fits together, then lists the decisions I made where the proposal (v9.6) left a gap. Each decision is labelled **C1–C12**. The proposal's own open questions are labelled D1–D17 (`ReportProposal/docs/20-open-questions.md`), and some of the decisions below answer one of them.

These are frozen in contract v1.0.0. The "Check with" column says who should still look at each decision; changing one follows the version rules in the README.

## How it fits together

One patient visit goes through three stages. Each stage gets its own Case Graph:

| Stage | Trigger | Graph | Who reviews |
|---|---|---|---|
| T1 | Voice Agent intake + vitals | Reader: Text, Reader: Vitals → Red-flag → Reasoning (department) | Nurse |
| T2 | Lab or image results arrive | Readers (text, vitals/labs, CXR/CT/MRI) → Red-flag → Reasoning (care) | Doctor |
| T3 | Doctor enters new orders | Reader: Text, Red-flag, Pharma Agent | Pharmacist |

`examples.py` has all three for one synthetic patient. They are exported to `schemas/examples/`.

**The lifecycle of one graph:**

1. **Data arrives.** Every item has `available_at`. That is when the system first had it, and it is what time control uses.
2. **Snapshot.** The Compiler takes the patient's items with `available_at` ≤ the assessment time. Nothing later can leak in.
3. **Compile.** The Compiler picks nodes from the Node Library (Table 3.1) and wires them by type. `check_graph()` says whether the result is valid.
4. **Execute.** Each node gets Snapshot items and/or upstream outputs. The Executor:
   - checks the cache by `CacheKey`;
   - runs the Provider through the Gateway;
   - checks the output with `check_output()`;
   - stores it.
5. **Human Checkpoint.** Staff review every output that reached their checkpoint. Their decision becomes a `ConfirmedResult`, which is saved as **new patient data**.
6. **Next stage.** The next graph's Snapshot includes that confirmation, so T2 knows what the nurse decided at T1.

**Data policy** follows the data. Anything built from `local_only` input is `local_only`. MIMIC and hospital data are always `local_only`. The Gateway refuses to send `local_only` data to an external Provider.

## Decisions

| # | Decision | Check with |
|---|---|---|
| C1 | A checkpoint decision is per output | Dashboard + Backend owners |
| C2 | When Reasoning abstains: one rule per task | Wan + clinical advisor |
| C3 | `IntakeFields` is the Voice Agent v1 output | Voice Agent owners |
| C4 | Confirmed results flow forward as patient data | Team |
| C5 | The server owns identity, time and policy; the first decision wins | Backend owner |
| C6 | The Executor checks each output against its real inputs | Executor owner |
| C7 | Voice sessions have a status lifecycle | Voice Agent + Dashboard owners |
| C8 | Department stays a free string for now | Team (blocked on D9) |
| C9 | CT-RATE and BraTS default to `local_only` | Wan |
| C10 | Local FEST and DDInter drug–drug interaction screening for selected TMT products | Team, pharmacist validation |
| C11 | Alerts go to every checkpoint; one checkpoint and reviewer per stage | Team |
| C12 | Stored records are append-only | Backend owner |

### C1. A checkpoint decision is per output

**Problem.** A checkpoint shows several outputs at once, for example the summary, the department suggestion and the alerts. Before this change, one decision could carry only one `final_output`.

**Decision.** One submission per checkpoint (`DecisionRequest`), holding one review per output shown (`OutputReview`):
- `confirm` keeps the original output, with the same `output_id`.
- `edit` stores a new output with a new `output_id` and the same type. The original is never changed.
- `reject` stores nothing.
- Alerts are reviewed too; `confirm` means "acknowledged".

The Backend returns 422 if any output shown at the checkpoint has no review. `ConfirmedResult.accepted()` gives the confirmed and edited outputs.

**Why.** The nurse may agree with the summary but change the department. A single all-or-nothing decision can't record that.

### C2. When Reasoning abstains: one rule per task

**Decision.** Abstention is decided by a rule, not by model confidence. The rules are in `TASK_REQUIREMENTS`:
- **Department (T1)** needs intake text **and** vitals.
- **Care (T2)** needs intake text, vitals, **and at least one** test result (lab, CXR, CT or MRI).

`missing_for_task()` returns the unmet labels, and they go straight into `Abstention.missing_data`.

"Available" means the data type actually reached the node through a Reader. It is worked out from `Findings.read_types` and `ImageTokens.read_type`. If an ablation removes the only CXR Reader, the CXR no longer counts, and the node may abstain. That is intended.

**Why.** "CT *or* MRI" and per-task differences can't be written as one flat list of required inputs, which was the old design. This also matches proposal 3.5: T2 happens only once results exist. Whether the doctor should get suggestions before any test is ordered is still proposal question D15.

### C3. `IntakeFields` is the Voice Agent v1 output

**Decision.** Keep the current fields:
- chief complaint
- onset
- symptoms
- allergies
- medications
- past history
- `missing_fields`

After the freeze, changes are additive only: new optional fields are fine, but nothing is renamed or removed.

**Why.** The Voice Agent and the Reader: Text both depend on these fields. A stable v1 lets both teams start now.

### C4. Confirmed results flow forward as patient data

**Decision.**
- `ConfirmedResult` is a patient data item, and Reader: Text accepts it.
- Later graphs use only `accepted()` outputs. Rejected outputs never flow forward.
- A pending T1 checkpoint stays pending when T2 compiles, and T2 only sees T1 results that were actually confirmed. This answers proposal question D1.
- **A confirmation does not trigger recompilation by itself.** The next stage's graph picks it up.

**Why.** If each confirmation started a new graph, confirming T1 would create T1 v2, which would need confirming again, and so on.

In the demo, the nurse changes the department to `emergency`, and the T2 Reader: Text reads that decision.

### C5. The server owns identity, time and policy; the first decision wins

**Decision.**
- **Set by the server, never by the client:** the actor and role (from the login), `available_at` for live entries (receipt time), and a confirmation's `data_policy`. The policy is the most restrictive of the reviewed outputs, rejections included.
- **Two reviewers on one checkpoint:** the first decision wins, and a second gets 409.
- **IDs:** the client generates them. Posting the same item again does nothing new. Reusing an ID for a different item returns 409.

**Why.** This keeps the client simple and makes retries safe. It also keeps the audit trail trustworthy.

### C6. The Executor checks each output against its real inputs

**Decision.** `check_output(output, inputs)` must return no problems before an output is stored:
1. every id in `cites` was among the node's actual inputs;
2. if any input is `local_only`, the output is `local_only`.
3. a Reader's `read_types` / `read_type` match the data items it actually received. These fields decide when Reasoning abstains (C2), so a Provider must not be able to claim data it never read.

The Executor sets `data_policy` from the inputs. It never uses `cites`, because the model writes `cites` and can leave things out.

**Why.** The Dashboard trace shows `cites`, so they must not be invented. The policy rule is what stops MIMIC-derived text from reaching an external API.

2026-12-09: own_model Providers that declare image input produce Findings for reader_cxr; ImageTokens remain deferred until the connector is trained. A ProviderRef marks such a Provider with the param `image_input: true`, and `produces()` reads it, so the Compiler, the Executor and `check_graph()` agree. The checks above apply unchanged to these Findings.

### C7. Voice sessions have a status lifecycle

**Decision.**
- Statuses: `active` → `extracting` → `completed` | `failed` | `expired`.
- The join `token` is returned only while the session is `active`.
- A `completed` session must point to the saved `ClinicalText` (`result_item_id`). A `failed` session must say why.
- At most one active session per patient.
- After a browser reload, the dashboard finds the session again with `GET /voice/sessions?patient_id=…`.
- Status changes are pushed as `voice_session_updated` events.

**Why.** The dashboard needs to know when the intake text exists, and it must survive a reload without starting a second session.

### C8. Department stays a free string for now

**Decision.** `DepartmentSuggestion.department` is a string until the department mapping table exists (proposal D9). At that point it becomes an enum, which is a breaking change, so it should be done before Sem2 evaluation.

The staff referral action has its own list of supported destinations from the nurse design. A staff choice creates a `nurse_handoff` receipt with the T1 basis if one exists. The doctor worklist carries the same encounter and the recorded department. Model suggestion and checkpoint payloads retain the original department field.

### C9. CT-RATE and BraTS default to `local_only`

**Decision.**
- Sources with a default: MIMIC and hospital data are always `local_only`. Synthetic and Voice Agent data default to `external_allowed`. CT-RATE and BraTS default to `local_only`, and an item can say `external_allowed` explicitly once the licence is checked.
- Staff entries and checkpoint confirmations have no default and must always state a policy.

**Why.** The safe default costs nothing; forgetting to set it can't leak data. Proposal question D11 (which data allows the Provider-swap experiment) depends on that licence check.

### C10. Local drug–drug interaction screening

**Revised 23 Nov 2026.** Port the MedRec TH product matcher and offline FEST screening. The
backend resolves explicitly selected active TMT products to versioned FEST ATCs and shows
potential rules and coverage in `MedicationIssues.fest_screening`. It also checks exact
TMT ingredient names against the locally indexed DDInter public CSV export. The report retains
each source's findings and coverage. Clinical staff record the allergy history and the pharmacist
reviews conflicts, source conditions and actual exposure at T3.
**Revised 29 Nov 2026.** Allergies are also matched by drug class: a recorded allergy that names
a class, or a drug in one, is compared with each order's WHO ATC codes from the local FEST
ingredient index, so penicillin against amoxicillin (from TMT or typed as free text) is a possible
allergy conflict. The class table covers 13 classes, and a match never blocks an order.
See [TMT matching and medication screening](docs/tmt-reconciliation.md).

### C11. Alerts go to every checkpoint; one checkpoint and reviewer per stage

**Decision.**
- Every Red-flag node sends Alerts **directly** to **every** Human Checkpoint in the graph. So yes, the pharmacist sees alerts. This answers proposal question D14, following Table 3.1.
- Each stage graph has one checkpoint. Results go to a fixed reviewer, enforced by `check_graph()`:
  - `DepartmentSuggestion` → nurse
  - `CareSuggestion` → doctor
  - `MedicationIssues` → pharmacist
- The T3 graph has no Reasoning node: it is Readers, Red-flag and the Pharma Agent, ending at the pharmacist.

**Why.** An alert hidden from a reviewer is a safety gap. Fixed role routing stops a graph from sending the nurse's decision to the wrong person.

### C12. Stored records are append-only

**Decision.** There are no update or delete endpoints for items, outputs, graphs or confirmations. A change is always a new record with a new id: an edit is a new output, Regenerate makes a new graph version, and a correction is a new item.

Python objects are not frozen; the Backend storage layer enforces append-only. This needs no contract code.

## Not decided here

These belong to other parts of the project and do not change the contract shape:
- Red-flag rule content (proposal D8, D16). The demo runs `synthetic-0.5` (vitals, shock index, a NEWS2 score from the newest Vitals item, Thai/English symptom phrases on the raw intake, a relative's turn read as describing the patient, and the gap fixes from the card-first synthetic set), still unreviewed.
- MIMIC-CXR availability time (proposal D5).
- How CT appears in the demo (proposal D17).
- Auth design (R61). It is in the backend (`backend/src/medx_backend/permissions.py`): staff log in with a JWT, machine callers use service tokens. The contract only fixes `/auth/login` and `/me`.
