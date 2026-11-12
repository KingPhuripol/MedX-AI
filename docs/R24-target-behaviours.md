# R24 · Target behaviours for the project's model

Schedule task S1-R24 (Wan & Nano, weeks 4–5): "Define target behaviours: node-schema JSON output, cite available data, abstain when data missing."

This page is the spec that SFT data (R25), the pilot SFT (R26), the evaluation scripts (R21) and serving (R28) all build from. The code is in `src/medx_contracts/model_io.py`, and the JSON schemas are in `schemas/model/`.

## How a model call works

1. **The Executor builds the prompt.** `render_inputs()` turns the node's inputs into text. Each block is headed by the id the model must cite:
   - Snapshot items and upstream outputs appear as text.
   - Images are listed as `(image attached)` and sent as images by the Gateway; for the own model they arrive as ImageTokens.
   - A staff decision shows only what staff accepted.
2. **If a rule says data is missing, the model is not called.** `rule_abstention()` stores an `Abstention` straight away (DESIGN.md C2).
3. **The model replies with a small JSON object** called the *response*. It has no ids, times or data policy; the Executor fills those in.
4. **The Executor checks and stores.** `to_outputs()` wraps the response into stored outputs and runs `check_output()`. If anything fails, the Executor stores nothing, logs the problem and marks the node failed.

```text
[it-intake] ClinicalText
{"event_time": "2026-11-12T09:00:00+07:00", "kind": "intake_conversation", "text": "ผู้ป่วย: เหนื่อยหอบมา 2 วัน ...", ...}

[o-t1-vitals] Findings
{"read_types": ["Vitals"], "summary": "Tachycardic, tachypneic, febrile, SpO2 91%.", ...}

[it-cxr] CXRImage (image attached)
```

## What each node replies with

| Node | Response | Stored as | Schema |
|---|---|---|---|
| Reader: Text, Vitals & Labs, and image Readers that answer in text | `ReaderResponse` | `Findings` | `schemas/model/reader-response.json` |
| Reasoning, department (T1) | `DepartmentResponse` or `AbstainResponse` | `CaseSummary` + `DepartmentSuggestion`, or `Abstention` | `reasoning-department-response.json` |
| Reasoning, care (T2) | `CareResponse` or `AbstainResponse` | `CaseSummary` + `CareSuggestion`, or `Abstention` | `reasoning-care-response.json` |
| Pharma Agent (own model) | `PharmaResponse` | `MedicationIssues` | `pharma-response.json` |

Red-flag and the rules-based Pharma Agent don't call a model. An image Reader on the own encoder outputs ImageTokens and writes no text.

## The behaviours

Each behaviour lists the rule, how it is enforced, how it is measured (R21) and what SFT data needs (R25).

### B1. Reply in the node's JSON schema

- **Rule.** The reply is one JSON object that matches the node's response schema, with nothing around it.
- **Enforced.** Serving uses guided decoding: vLLM `response_format = {"type": "json_schema", "json_schema": {"schema": response_schema(...)}}`. `parse_response()` validates the reply.
- **Measured.** The share of replies that are valid **without** guided decoding (`parse_response` returns no error). Target: ≥ 99% after SFT.
- **SFT data.** Every assistant turn is exactly the target JSON.

### B2. Cite only data that was shown

- **Rule.**
  - `cites` lists the ids of the inputs the answer is based on.
  - Only ids that appear in the prompt are allowed.
  - Summaries and suggestions must cite at least one.
  - `Finding.evidence` follows the same rule.
- **Enforced.** `check_output()` rejects unknown ids, and the stored types reject a summary or suggestion with no cites.
- **Measured.**
  - Citation validity: the share of cited ids that were inputs. Target: 100%.
  - Citation presence: the share of suggestions with at least one cite.
- **SFT data.** Cites are taken from the inputs that actually support the label. Include distractor inputs that should **not** be cited.

### B3. Abstain instead of guessing

- **Rule.** There are two layers:
  - **Hard (Executor).** When a task's required data didn't reach the node (DESIGN.md C2), the model is never called.
  - **Soft (model).** When the data was there but doesn't support an answer, the model replies `{"status": "abstain", "reason": ..., "missing_data": [...]}`. Examples: the transcript never states a complaint, or an image is unreadable.
- **Measured.** Table 3.2 "Abstention": coverage (the share of cases answered) and accuracy on the answered cases, compared with a system that always answers.
- **SFT data.** Include soft-abstain examples, and **more** examples where the data is thin but enough, which must be answered. The model shouldn't learn to abstain whenever it is unsure. A target ratio is about 1 abstain to 5 answers.

### B4. Never invent a value

- **Rule.** Every vital, lab value, dose or duration in the reply must come from the inputs.
- **Measured.** `unsupported_numbers()` lists numbers in the reply that appear nowhere in the inputs. Report the share of replies with any. This is a screen, not proof: "2 days" written as "48 hours" is flagged.
- **SFT data.** Copy values exactly, with units.

### B5. Stay in the node's role

- **Rule.**
  - **Readers** report what the data says, as findings with `present` / `absent` / `uncertain`. They don't suggest departments or care.
  - **Reasoning** suggests; it never says a patient *has been* referred or treated. Staff decide.
  - **Care suggestions** list tests, data to collect, initial care and missing data. They don't prescribe a drug and dose; that's the doctor's order, which the Pharma Agent checks at T3.
  - **No confidence scores** (proposal 3.5: supporting and missing data only).
- **Measured.** Expert review on a sample (14-evaluation.md).
- **SFT data.** Write the targets to these rules.

### B6. Output language

- **Rule.** Text fields are in **English** with standard medical terms. The model must read Thai input. Department values are codes from the department table (DESIGN.md C8), and the dashboard shows Thai labels for them.
- **Why.** MIMIC labels and the evaluation are in English, and Thai hospital records commonly use English medical terms. A Thai-output option can be added later through `ProviderRef.params["output_language"]`, which changes the cache key.
- **Check with:** the team and the clinical advisor. This is the one choice here that isn't already in the proposal or DESIGN.md.

## One SFT example (for R25)

```json
{"messages": [
  {"role": "system", "content": "<task instructions for reasoning/department + the response JSON schema>"},
  {"role": "user", "content": "<render_inputs(node inputs)>"},
  {"role": "assistant", "content": "{\"status\":\"ok\",\"summary\":\"...\",\"department\":\"emergency\",\"rationale\":\"...\",\"cites\":[\"o-t1-text\",\"o-t1-vitals\"]}"}
]}
```

Build examples from snapshots, never from data after the assessment time (no leakage). Labels come from sources the model doesn't see (14-evaluation.md).

## Done when

- [x] Response schemas per node, exported to `schemas/model/`
- [x] Prompt input format with citable ids (`render_inputs`)
- [x] Rule abstention before the call, model abstention as a response
- [x] Response → stored output with checks (`to_outputs`, `check_output`)
- [x] Automatic checks for B1, B2 and B4 (`parse_response`, `check_output`, `unsupported_numbers`). B3 is measured with the Table 3.2 coverage and accuracy metrics, and B5 by expert review.
- [ ] Team confirms B6 (output language)
