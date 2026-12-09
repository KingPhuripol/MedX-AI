# medx-graph: the Case Graph runtime

The Compiler, Executor, Output Store interface and Regenerate compile (S1-R65 to R69), plus the
node handlers for T1 (S1-R74), T2 (image Readers, labs) and T3 (the rules Pharma Agent). It depends only on `medx-contracts`: no web framework, no database,
no Gateway. The backend plugs it in (see below).

```bash
cd graph && uv sync && uv run pytest -q && uvx ruff check .
```

Tests use synthetic data, an in-memory store and a fake model. They make no network or DB calls.

## Modules

| Module | What it does |
|---|---|
| `compiler.py` | `select_stage(item)`: which stage a new item starts (intake or vitals: T1; lab or image: T2; new order: T3; a ConfirmedResult: none). `compile_graph(snapshot, stage, profile, identity)`: builds one stage graph from a fixed template and validates it. `compile_regeneration(parent, snapshot, request, profile, identity)`: the child graph for a `RegenerateRequest`. `validate_graph()`: `check_graph()` plus "exactly one Human Checkpoint". `ProviderProfile`: which Provider each node gets, as data. All pure functions. |
| `profiles.py` | `demo_profile()`: own model for text and Reasoning, the CXR specialist (`SPECIALIST_CXR`, `specialist:cxr`) for Reader: CXR with the own model's Encoder as an approved alternative, rules for vitals/labs, Red-flag and the Pharma Agent. `profile_from_providers(name, gateway.list_providers(), {slot: provider_name}, approved=...)`: a profile whose model refs are `ProviderInfo.ref()` (pinned revision and effective params, prompt_version included); a `reader_cxr` slot the caller leaves out gets the first `specialist_model` that serves it. `medgemma_profile()`: the same, with MedGemma 2 E4B (`MEDGEMMA_E4B`, self-hosted, takes images) for Reader: Text, Reader: CXR and both Reasoning Nodes; the CXR Reader makes Findings. Not the default; a demo selects it. Duck-typed (`ProviderInfoLike`), so this package does not import the Gateway. |
| `ports.py` | Protocols the backend implements: `RunStore` (Output Store, run state, lease), `NodeRunner`, `ModelPort`; result types `NodeResult`, `NodeFailure` (with `FailureKind`), `ModelResult`, `CallBudget`; `model_failure(error)` maps a Gateway error to a NodeFailure. |
| `executor.py` | `execute(graph_id, store, runner, config=ExecutorConfig())`: runs a compiled graph until its Human Checkpoint is waiting, or the graph fails. |
| `memory.py` | `InMemoryRunStore`: a `RunStore` for tests and local runs. |
| `nodes/` | Handlers and `HandlerRegistry` (a `NodeRunner`); see "Node handlers" below. `t1_registry(model)`, `t2_registry(model)` (adds the image Readers) and `default_registry(model)` (adds the Pharma Agent; every stage). |

## Node handlers

| Node | Provider | Handler | Notes |
|---|---|---|---|
| Reader: Text | own / external model | `model.ModelHandler` | through the `ModelPort` (Gateway) |
| Reasoning (department, care) | own / external model | `model.ModelHandler` | `rule_abstention()` runs first in the Executor (C2) |
| Reader: Vitals & Labs | rules `rules:vitals` | `vitals.run_vitals_labs` | vitals table; labs use the item's flag or range, else `LAB_RANGES` |
| Red-flag | rules `rules:redflag` | `red_flag.run_red_flag` | raw vitals, the chief complaint and the intake conversation (`red_flag_symptoms`) |
| Reader: CXR | specialist / external model | `image.CXRReaderHandler` | one CXRImage through the `ModelPort`; the Gateway's specialist adapter returns a `ReaderResponse`, image bytes come through its FileResolver. Checks `read_types == [CXRImage]` (and an ImageTokens' `read_type` / `source_item_id`); empty `cites` become the image id |
| Reader: CXR | own model that takes images (`image_input: true` in its ref, e.g. `medgemma-2-e4b`) | `image.OwnCXRReaderHandler` | same path and checks as the row above: the image goes to the model and Findings come back |
| Reader: CXR | own model without image input | `image.own_image_unsupported` | `unsupported`: the Encoder (ImageTokens) path is not served yet, and waits for the trained connector |
| Reader: CT/MRI | any | `image.ct_mri_unsupported` | `unsupported`: 3D is deferred by design |
| Pharma Agent (T3) | rules `rules:pharma` | `pharma.run_pharma` | deterministic medication reconciliation, below |

Rules handlers refuse (`unsupported`) a Provider whose name or version is not their own, so the
CacheKey always names the rule set or dictionary that produced the output.

**Pharma Agent rules.** The encounter's active new-order lists are compared with each other,
with the prior and patient-reported lists, and with the medications and allergies in the intake
Findings. Dispensed lists are context only (contract `MedicationListKind`) and are not compared.
With a [local TMT catalogue](../docs/tmt-reconciliation.md), the rules compare exact
substance IDs and documented regimens for the same generic unit. The checks below describe the
bundled synthetic fallback.
Allergy text loses its reaction ("amoxicillin (rash)", "penicillin: hives"), and an entry whose name
and generic name are different dictionary drugs is checked against allergies for both (Augmentin with
generic name amoxicillin is the combination). Issues: `pharma.duplicate.same_ingredient` / `.same_class` (duplicate_therapy),
`pharma.allergy_conflict` (ingredient, class or allergy group; `.name` for an unknown drug whose name
holds the allergy term), `pharma.dose_out_of_range` and `pharma.dose_differs_from_list` (dose_mismatch),
`pharma.dose_unchecked` (no dose, or not mg / g / mcg), and
`pharma.not_in_dictionary` (an ordered drug) / `.compared` (a drug on a compared list): a drug the
dictionary does not know is always reported, never passed silently. Checks the rules could not make
are reported too: `pharma.identity_unclear`, `pharma.allergy_not_in_dictionary` (e.g. a food
allergy), `pharma.dose_not_compared` (a compared dose not in mg / g / mcg) and
`pharma.intake_missing` (no intake Findings, e.g. Reader: Text failed, so intake allergies were not
checked). The same drug at the same dose
is a continuation, not an issue. Each issue's `conflicting_sources` lists the input ids it came
from (MedicationList item ids, and the Reader: Text Findings output id for intake medications and
allergies); the output cites every list and Findings it read. An order with no issues still gives
a `MedicationIssues` with an empty list. Every issue goes to the pharmacist at `pharmacist_check`.

Contract v1.5.0 and later return local FEST and DDInter public CSV pair screening under
`MedicationIssues.fest_screening`. Each pair retains the original findings and coverage from
each source. The separate reconciliation findings cite patient items and intake evidence.
The pharmacist reviews the staff-recorded allergy history and any unchecked or conflicting entries.
T3 uses the latest reviewed home list for that encounter. Medicines confirmed as taking are
included alongside new orders. The omission rule uses the care plan's explicit order expectation.

## Dictionaries and rule sets

The bundled dictionaries are synthetic and require clinical review. The rules
handlers' Provider `model_version` names both the rule logic (`LOGIC_VERSION`) and the data version,
so changing either means a new CacheKey.

| Data | Where | Version | Content |
|---|---|---|---|
| Red-flag rules | `nodes/red_flag.py`, `nodes/red_flag_symptoms.py` | `synthetic-0.5` | 12 vital-sign thresholds, a shock index (HR / SBP >= 1.0 in one Vitals item), a NEWS2 score and 8 symptom rules in Thai and English |
| Vitals ranges and lab fallback ranges | `nodes/vitals.py` (`VITAL_RANGES`, `LAB_RANGES`) | Provider `logic-3+labs-synthetic-0.1` | 6 vitals; 10 common adult labs by name and unit, used only when a result has no flag and no range of its own |
| Drug dictionary | `nodes/pharma_rules.py` | `pharma_rules synthetic-0.1`, Provider `logic-9+synthetic-0.1` | 25 synthetic drug records with names, ingredients, allergy groups, and per-dose ranges |
| Local TMT catalogue | `data/pharma/tmt-catalogue.json` | Provider pins release and catalogue SHA-256 | Active Thai trade units, generic units, and exact TMT substance IDs |
| Allergy classes | `nodes/allergy_classes.py` | Part of `LOGIC_VERSION` | 13 drug classes (penicillins, cephalosporins, carbapenems, sulfonamide antibacterials, NSAIDs, opioids, ACE inhibitors, quinolones, macrolides, tetracyclines, aminoglycosides, aromatic anticonvulsants, beta-lactams) mapped to WHO ATC groups, each with a narrower scope for an allergy to one member; members come from the local FEST ingredient index |

`rules:vitals` was `synthetic-0.1`, then `synthetic-0.2` (lab fallback table); `rules:pharma` was
`synthetic-0.1`. Both moved to `logic-N+<data version>` on 18 Nov 2026.

## Stage templates

Node ids are stable: `read_text`, `read_vitals`, `read_labs`, `read_cxr_<item>`, `read_ct_<item>`,
`read_mri_<item>`, `red_flag`, `reasoning`, `pharma`, and the checkpoint `nurse_check`,
`doctor_check` or `pharmacist_check`. A Reader is added only when its data exists. Intake, vitals,
labs and images come from the Snapshot's encounter only. A Snapshot with no encounter reads only
items that have no encounter either (never another visit's items or ConfirmedResults), and its
graph never uses the cache.

Ids fit the backend columns (128): image Reader ids are cut to 64 characters with a hash of the
item id, and output ids (`o-{graph_id}-{node_id}-{suffix}`) are hash-shortened when needed
(`output_id_prefix`), so a 128-character item id or graph id always fits.

| Stage | Nodes (items) | Reviewer |
|---|---|---|
| T1 | Reader: Text (intake / chief complaint), Reader: Vitals (vitals), Red-flag (raw vitals), Reasoning (department) | nurse |
| T2 | T1 Readers (Reader: Text also reads this encounter's ConfirmedResults, DESIGN.md C4), Reader: Labs, one image Reader per image, Red-flag, Reasoning (care) | doctor |
| T3 | Reader: Text (intake), Red-flag (raw vitals), Pharma Agent (the encounter's new orders, prior lists, patient-reported lists) | pharmacist |

Edges, by type: every Reader sends what it makes to Reasoning; Reader: Text sends Findings to the
Pharma Agent; Red-flag sends Alerts to Reasoning and **straight to the checkpoint**; Reasoning
sends CaseSummary, its main result and Abstention to the checkpoint; the Pharma Agent sends
MedicationIssues to it.

**Red-flag reads only deterministic inputs:** its raw Vitals items, the encounter's raw chief
complaint and intake conversation (contract 1.6.0), and Findings from rules Readers (`read_vitals`,
`read_labs`). It never reads `ClinicalText.extracted`. Model Readers are not wired into it, so a
stalled or failed model never delays or removes the Alerts. With no vitals and no rules Reader at all, `check_graph()`
still needs Red-flag to have an input, so the Compiler keeps the model Readers' Findings edges
into it; the Executor neither waits for nor reads them, Red-flag runs on no input and says so in
a `coverage.no_vitals` Alert, and the checkpoint opens.

**Symptom rules (synthetic-0.2, 25 Nov 2026).** `red_flag_symptoms.py` matches a starter lexicon
in Thai and English: chest pain, stroke signs, severe breathing difficulty, loss of consciousness
or sudden confusion, seizure, severe bleeding, tongue or throat swelling, and suicidal thoughts.
It reads a chief complaint's text and the labelled turns of an intake conversation. A clear report
from the patient is CRITICAL. An uncertain or past mention, a relative's report, or a short "yes"
to an agent's question about the symptom is a WARNING. A denial in the same clause ("ไม่มีอาการ
เจ็บหน้าอก", "no chest pain"), another person ("my mother") or a hypothetical ("if") raises
nothing. One Alert per rule cites every item that raised it. INFO coverage Alerts say when there
was no intake text, or none the rules can read (only unlabelled transcript, or `[partial]` turns).
Each occurrence is judged on its own words: a time or doubt cue stops at the next symptom phrase,
and a negation that may cover a list ("no fever and chest pain") gives a WARNING, not silence. A
"yes" counts only as a whole reply ("ใช่ค่ะ", "yes, I do"). Graphs pinned to `synthetic-0.1` still
run the 12 thresholds alone, so graphs compiled before the upgrade finish, recover and regenerate.

**A relative describing the patient (synthetic-0.3, 26 Nov 2026).** At intake a relative names the
patient by their relation: "คุณพ่อเจ็บหน้าอกอยู่ตอนนี้ค่ะ" (my father has chest pain now). 0.2 read
the relation word as another person and raised nothing. 0.3 reads relation words in a relative's
turn as the patient, so the mention raises a WARNING like any relative report. A relative's bare
"yes" to the agent's question about the patient ("คุณพ่อเจ็บหน้าอกไหมคะ" / "ใช่ค่ะ") also raises
one. Denials and hypotheticals still raise nothing. Chief complaints and the patient's own turns
are unchanged ("แม่ผมเจ็บหน้าอก" from the patient is still someone else). A relative who mentions a
third person ("พี่ชายผมก็เคยเจ็บหน้าอก") now gets a WARNING too, which errs toward staff reading
it. Graphs pinned to `synthetic-0.2` keep the 0.2 behaviour. On the card-first synthetic set
(`outputs/medx-synthetic-gen-20261126/`), relative cases caught went from 34/65 to 53/65 with no
change on other-person or negated cases; the 12 still missed are lexicon gaps.

**NEWS2 (synthetic-0.5, 28 Nov 2026).** The node scores NEWS2 (RCP chart 1, SpO2 scale 1) from the
newest Vitals item that has any NEWS2 value, ordered by event time, then available time, then item ID.
It does not fill gaps from older items. RR, SpO2, SBP and HR round half up to whole numbers and
temperature to one decimal. The score goes in `Alerts.early_warning` with all seven parameters. A
total of 7 or more is CRITICAL `news2.score_ge_7`; 5-6 is WARNING `news2.score_ge_5`; otherwise any
single parameter scoring 3 is WARNING `news2.single_parameter_3`. A missing parameter makes the score
a lower bound (`coverage.news2_incomplete`), and no NEWS2 value gives `coverage.news2_not_scored`.
Graphs pinned to 0.4 keep the 0.4 behaviour and output no score. A staff edit of the Alerts output
cannot change the score: the backend keeps the one the node produced. The thresholds are the
published ones, but the clinical advisor has not reviewed how MedX uses them.

**Gap fixes (synthetic-0.4, 27 Nov 2026).** The card-first synthetic set showed the other gaps.
0.4 fixes them:
- siblings (พี่ชาย, พี่สาว, น้องชาย, น้องสาว, พี่เขา, น้องเขา) count as another person. พี่ alone
  doesn't, because a patient often calls themself พี่;
- in mixed text, Thai cues around an English phrase count ("ไม่มี chest pain", "เมื่อวานมี lip
  swelling"). English "I" still marks the patient ("พี่ชายพามา I have chest pain" alerts);
- more denial forms: "ไม่ได้มี…", "ไม่ได้คิดอยาก…", "ไม่มีความคิด…", a denied symptom's result ("ไม่ได้
  หอบจนหายใจแทบไม่ออก"), a Thai list with a short qualifier before หรือ, and an English list across
  commas after a denied phrase ("I don't have any facial drooping, weakness on one side, or slurred
  speech"). An item joined by "or" / "nor" is denied; one joined by "and" or nothing is a WARNING;
- doubt over a whole clause ("not sure if", "can't tell if") is a WARNING, and its "if" is no longer
  read as a hypothetical;
- yesterday / last night and เมื่อวาน / เมื่อคืน are past cues, but not after since / started /
  ตั้งแต่ / เริ่ม;
- Thai worry ("กลัวว่า…จะ", "กังวลว่า…อาจ") is a hypothetical unless a cause, "จาก" or "ตอนนี้"
  shows the symptom is present;
- "คนที่<symptom>…คือพี่ชาย" names someone else;
- the lexicon gains common wording ("หายใจลำบากมาก", "severe trouble breathing", "throwing up blood",
  "killing myself", "มุมปาก…ตก", "เคยชัก" as a past mention).

On the 716 agreed synthetic cases, correct calls went from 369 (0.3) to 519. Leaving out the
paraphrases (written to avoid the 0.2 lexicon) and corrected statements (which still alert by the
documented design), it is 482 of 493, and no case 0.3 got right went wrong. Graphs pinned to
`synthetic-0.2` or `0.3` run exactly as before: levels 2 and 3 gave the same hits as the committed code
on 50,802 synthetic items (47,068 texts and 3,734 conversations).
Known gaps: ASR errors, synonyms not in the lexicon, caregiver reports without a speaker label.
The lexicon and severities need the clinical advisor's review (proposal D16).

T1 and T3 compiled from `medx_contracts.examples` match `demo_t1_graph()` and `demo_t3_graph()`
except for that: the examples (Figure 3.2) wire `read_text -> red_flag`, ours do not, because
Red-flag there already has the raw vitals. T2 also differs on purpose: vitals and labs get
separate Readers (so a new lab does not invalidate the vitals cache), and the CXR Reader is named
after its item.

## How the backend plugs in

1. **Compile.** In `compile_trigger.py`: `select_stage(item)`; build the Snapshot (pin the items,
   serialize per patient); `compile_graph(...)`; save the graph, its Snapshot, one pending
   `NodeRun` per node and a `graph_compiled` event in one transaction (what
   `InMemoryRunStore.add_graph` does). A `CompileError` is a visible failure, not a silent skip.
   The profile comes from `profile_from_providers(...)` over `gateway.list_providers()`, so every
   model ref is pinned (`model_version`) and carries its effective params and `prompt_version`;
   the Compiler rejects a model Provider without `model_version`.
2. **Run.** Start `execute(graph_id, store, runner)` as an asyncio task. `runner` is
   `default_registry(model)` where `model` adapts the Gateway to `ModelPort.run_node(provider, ctx,
   inputs, *, max_calls, call_id_sink)`. The adapter must:
   - call `medx_gateway.tasks.run_node(gateway, provider, ctx, inputs, call_id_sink=call_id_sink,
     max_calls=max_calls)` and honour the budget: at most `max_calls` HTTP calls, the repair
     included (`max_calls=1` is one call, no repair);
   - pass `call_id_sink` through, so a node that times out keeps the id of the call in flight;
   - map a returned NodeResult to `ModelResult(outputs, abstained=isinstance(response,
     AbstainResponse), call_ids, problem)` (non-empty `problems` -> `INVALID_OUTPUT`), and a raised
     `GatewayError` to `ModelResult(problem=model_failure(error), call_ids=error.call_ids)`.
     `model_failure` gives `TRANSIENT` only when `error.transient` is true, so a 401 or a refusal
     is never retried.
3. **Recover.** A periodic scan in the backend runner (not this package) finds graphs that are
   `compiled` or `running` with no live lease and calls `execute` for them; on startup it does the
   same. Model dispatch is at least once across a crash: a node that was running when its worker
   died runs again, so the Gateway may see the call twice (both are in its call log). Deduplicating
   or accepting that is the backend's job.
4. **Regenerate.** `compile_regeneration(...)` with the parent's stored Snapshot, then save and run
   the child like step 1 and 2. Pass the caller's `RegenerateRequest` as is: each override is
   resolved to the profile's own ProviderRef, and different params are rejected.

### What the backend's `RunStore` must do

Each method is one transaction with its own session (never shared between tasks). The lease row
(graph_id, owner, token, expires_at) fences every write: each mutating method locks that row
(`SELECT ... FOR UPDATE`) and checks the token and `expires_at > now()` **in the same transaction**
as its write, and raises `LeaseLost` otherwise. A check in a separate transaction is not enough: the
lease could expire and be taken between the check and the write.

| Method | Must |
|---|---|
| `claim(graph_id, owner)` | Take the lease row for the graph with a new token and `expires_at = now() + lease_s` (or return None if a live one exists; an expired one may be taken over). |
| `renew(claim)` | Extend `expires_at` if the token still matches and the lease has not expired; otherwise raise `LeaseLost`. The Executor renews about every `lease_s / 3` and cancels the run if this fails. |
| `release(claim)` | Delete the lease row only if its token is this claim's (a stale worker must not free a newer worker's lease). |
| `load(graph_id)` | Return the graph, its stored Snapshot, its status and every node run. |
| `load_outputs(ids)` | Return outputs by id, across graphs (cache reuse points to earlier graphs). |
| `lookup_cache(scope, key)` | Newest `done`/`cached` run with this `cache_key` in this patient + encounter whose outputs all exist. Never checkpoints, staff edits or failed runs. Return None when `scope.encounter_id` is None. |
| `set_graph_status(claim, status)` | Update the graph row. |
| `start_node(claim, run)` | Save the running row and publish `node_updated`. |
| `finish_node(claim, run, outputs, graph_status=None)` | In one transaction: insert the new outputs (with `cache_key`), save the run, set the graph status if given, publish `node_updated`. Raise `LeaseLost` if the claim is stale. The Executor passes `graph_status=failed` with the skipped checkpoint, so no subscriber sees the checkpoint skipped while the graph still says running. |
| `open_checkpoint(claim, run)` | In one transaction: checkpoint run `waiting_confirmation`, graph `waiting_confirmation`, `node_updated` and `checkpoint_waiting`. |

Also: `checkpoints.py` treats only done/cached/skipped as finished, so a reviewed graph whose
Reasoning node failed would never become `completed`. It should count `failed` and `skipped`
runs as finished once the checkpoint is decided.

## Executor rules

- Ready nodes run concurrently, limited by a global semaphore and one per Provider.
- A node starts once every node it depends on has a terminal run stored. Red-flag depends only
  on rules nodes, never on a model Reader.
- One deadline per node covers semaphore waits, attempts and the retry.
- Call budget: `max_attempts` (2) Gateway calls per node, the repair call included. The first
  attempt gets `max_calls=2`; after a `transient` failure that used one call, the retry gets
  `max_calls=1` (no repair). Only `transient` failures are retried; `refused`, `unsupported`,
  `invalid_input`, `invalid_output`, `timeout` and `error` are terminal. Call ids reach the run
  through a sink as each call starts, so a timed-out node keeps the id of the call in flight.
- Reasoning abstains by `rule_abstention()` before any model call (`done` + Abstention): the
  hard gate, C2. A model may also abstain softly when its data does not support an answer (R24
  B3, `model_io.py` behaviour 3); that Abstention is stored as the node's only output (`done`).
- Outputs are checked before storing: allowed types, count, ids from the run context and
  `check_output()`.
- Cache hit: status `cached`, the earlier output ids, no model call, no call ids. A result built
  on partial inputs (any upstream node, direct or not, failed or was itself partial) is stored
  without a `cache_key`. A graph with no encounter never looks up or writes cache keys.
- Red-flag fails: downstream nodes are skipped, the checkpoint is not opened, the graph fails
  (in the same store call as the skipped checkpoint).
- Reasoning fails, times out or its handler is cancelled on its own: the run is stored as
  `failed` and the checkpoint still opens with the Alerts. A cancellation of the whole run (lease
  lost, worker stopping) writes nothing; recovery reruns the node.
- Lease: renewed about every `lease_s / 3`; a failed renewal cancels the run and nothing more is
  written. The lease is released, fenced by its token, when `execute` returns.
- Recovery: done, cached, skipped, failed and waiting runs are kept; pending and interrupted
  runs run again. A stored `done` run without a `cache_key` counts as partial for its downstream.

## Not done yet

- CT/MRI Readers (3D deferred by design) and the own model's image Encoder (ImageTokens): their
  nodes compile but run as `unsupported` with the reason. The default CT/MRI placeholder
  (`unsupported:ct-mri`) has a Findings interface so other test results can reach either
  Reasoning Provider. To switch a graph with the earlier own-model CT/MRI placeholder to
  external Reasoning, include the current CT/MRI placeholder in the Reader overrides.
- An own-model (LLM) Pharma Agent: only the rules Provider has a handler.
- Route-specific dose range checks and pharmacist-reviewed allergy cross-reactivity rules.
- The dictionaries need a pharmacist's and the clinical advisor's review before any use beyond
  synthetic data. Red-flag's symptom rules read the raw intake text with a synthetic lexicon
  (synthetic-0.4, unchanged in 0.5); the clinical advisor still has to approve the rules (proposal D8/D16). Still
  missed on the synthetic set: "faint" and "pass out" (left out because "I feel faint" is not loss of
  consciousness), a relation word inside a phrase ("ลิ้นน้องชายหนูบวม"), a Thai gloss in brackets
  ("ไม่ได้ชัก (seizure)"), and doubt about colour rather than a phrase ("ไม่แน่ใจว่าเป็นเลือดหรือ
  food coloring"). Corrected statements still alert by design, and that remains a team decision.
- Red-flag scores that need data the contract lacks (NEWS2, GCS: supplemental oxygen, consciousness).
Done since: the T2 and T3 handlers above (image Readers, lab fallback ranges, the rules Pharma
Agent), and the backend runs `default_registry` and registers `rules:pharma` on the Gateway, 18 Nov
2026. Before that: the backend wiring (`backend/src/medx_backend/runtime/`: compile jobs, the Postgres
`RunStore`, the Gateway model port and call log) and a CI job for this package, 18 Nov 2026.

## Review notes, 18 Nov 2026

Codex reviewed the runtime. Fixed: lease renewal and fenced release; Red-flag on deterministic
inputs only; checkpoint after terminal stored runs; pinned model versions and encounter-less
graphs without cache; Gateway call budget and `transient`-only retry; transitive partial inputs;
server-side Regenerate overrides and template check; id lengths; `removed_node_ids` for this
version only; graph failure written with the skipped checkpoint. Also changed: a model-authored
Abstention is now stored instead of rejected (R24 B3 allows soft abstention; C2 is the rule gate).

Skipped on purpose:
- Per-graph Provider semaphores do not bound load across graphs: the real limit is the shared
  Gateway's, so a cross-graph limit belongs there.
- `input_hash` depends on edge order for graphs not made by the Compiler: we only run
  Compiler-made graphs, whose edges are sorted.
- Persisting the Snapshot cutoff with the trigger: the backend does it in wave 2.

Second round (T2/T3 handlers). Fixed: T3 compares all of the encounter's new orders, not just the
trigger; allergy reaction text and brand/generic combinations; unchecked allergies, identities,
doses and a missing intake are issues, not a clean result; one dose issue per conflicting dose;
CXR Findings must say something and cite only the input image; lab unit spellings (`µL`); unchecked
lab results are marked; rules versions name logic and data. Skipped on purpose:
- A cached CXR Findings is not re-checked against the CXR rules: only the Gateway writes them and
  it builds `read_types` from the one image, so a bad entry needs another producer.
- Dispensed lists stay out of reconciliation: the contract marks them context only. A team question
  if the pharmacist wants them compared.
- Earlier active orders are checked again at each T3 checkpoint. An order list named by
  `supersedes_item_id` drops out once its replacement enters the Snapshot.

## Review notes, 27 Nov 2026 (Red-flag synthetic-0.4)

Codex gpt-6.2-sol reviewed 0.4 against the rule "a missed alert is worse than an extra WARNING". It
found six ways an early draft dropped a CRITICAL that 0.3 raised, and all six are fixed and tested:
- a Thai qualifier that ended a sentence ("ไม่มีหน้าเบี้ยวค่ะ แล้วก็เจ็บหน้าอกมาก");
- "ไม่มีแรงจนหายใจไม่ออก" read as a denial, when ไม่มีแรง means weak;
- a cleft that reached a second คือ ("คนที่หายใจไม่ออกคือผม คนที่โทรคือพี่ชายผม");
- English "I" ignored in mixed text ("พี่ชายพามา I have chest pain");
- worry about a present symptom ("กังวลว่าอาจเป็นหัวใจวายจากอาการเจ็บหน้าอกตอนนี้");
- a comma list opened by a clause with no denied phrase ("I don't know, it's new, or chest
  tightness…").

A second round found seven nearby cases, all fixed and tested in `test_codex_second_review_of_0_4`:
- the agent's question "พี่ชายพาคุณมาส่ง ตอนนี้คุณเจ็บหน้าอกไหม" was read as about the brother (คุณ
  now counts as the patient; "คุณแม่" is still another person);
- a worry followed by a direct report ("กังวลว่าจะเป็นหัวใจวาย ผมเจ็บหน้าอกมาก");
- "ไม่ได้หายใจเต็มปอดจนเจ็บหน้าอก" read as a denial (only denied breathlessness now covers its
  result);
- a cleft whose patient is named with เป็น ("คนที่หายใจไม่ออกเป็นผม คนที่โทรคือพี่ชายผม");
- the Thai list qualifier, now a short whitelist (ข้างเดียว, ครึ่งซีก, มาก…) before หรือ;
- an English list item that reports onset ("…, or throat swelling started just now");
- English "I" straight after Thai with no space ("พี่ชายพามาI have chest pain").

A third round confirmed those seven and found five more, all fixed and tested in
`test_codex_third_review_of_0_4`:
- a denial carried along a list onto a phrase with its own verb ("I don't have facial drooping and
  slurred speech is getting worse");
- a separate cause read as the denied one's result ("ไม่ได้หอบ ไอจนเจ็บหน้าอก");
- a worry followed by a subjectless report with a duration ("กังวลว่าจะเป็นหัวใจวาย
  เจ็บหน้าอกมาสองชั่วโมงแล้ว");
- a sibling named before "คนที่เจ็บหน้าอกคือผม";
- "ถ้าถามว่า…" read as a conditional ("ถ้าถามว่าเป็นอะไร ตอนนี้ I can't breathe").

Each round found new edge cases near the last ones. That is the limit of a lexicon: the clinical
advisor's review and the Thai-speaker review of the Red-flag sheet decide when it is good enough.

## Review notes, 25 Nov 2026 (Red-flag synthetic-0.2)

Codex gpt-6.2-sol designed the symptom rules and reviewed the build twice. Fixed: denials that
span a verb ("ไม่ได้คิดฆ่าตัวตาย") or cover a list ("no chest pain or throat swelling"); a negation
that may cover a list ("no fever and chest pain") now gives a WARNING; "another person" needs the
patient not to be the subject after it ("พ่อพาผมมาเพราะผมเจ็บหน้าอก" alerts, "แม่ผมเจ็บหน้าอก"
doesn't); every occurrence is judged, nested Thai phrases aren't judged twice, and time cues stop at
the next symptom; English and Thai are matched separately in mixed text; "yes" must be the whole
reply; graphs pinned to `synthetic-0.1` still run; the queue counts cached Red-flag Alerts and each
critical rule once per visit; an allergy from any visit refreshes T3 and makes every older pending
pharmacy review stale.

Skipped on purpose:
- NEWS2 and GCS: the contract's Vitals has no supplemental oxygen or consciousness level, so a score
  would rest on guesses.
- A backend test for a cached Red-flag Alert reaching the queue: building a running graph whose
  Red-flag is a cache hit takes a decided earlier graph with identical inputs; the query change is
  small and the uncached path is tested.
