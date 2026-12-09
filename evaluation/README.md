# MedX evaluation runner

`medx_eval` runs a file of cases through the Case Graph and through a Single-Prompt baseline, scores both against
gold labels, and writes the numbers for Table 3.14. It is ready before the fine-tuned model exists: point it at any
Provider in the Gateway's Providers file and run one command.

Every report is labelled **System Evaluation**. The answers are scored by script against gold labels. No nurse,
doctor or pharmacist has reviewed them.

```bash
cd evaluation
uv sync
uv run pytest -q                  # no network; scripted fake models and a fake HTTP endpoint
uv run python -m medx_eval run \
    --cases tests/fixtures/cases.jsonl \
    --providers ../gateway/src/medx_gateway/providers.json \
    --out results/ --mode both --seed 0
```

The package does not change `graph/`, `gateway/` or `src/medx_contracts`. It uses `compile_graph`, `execute` and the
node handlers from `medx_graph`, and sends every model call through `medx_gateway.Gateway`, so the data-policy
guard, Provider pinning and the call log apply as in the backend.

## What it measures

| Measurement | Where it comes from |
|---|---|
| Task accuracy per stage | Outputs compared with `gold` (below) |
| Cost: model calls and wall time per patient | Gateway call ids on each node run; time around the Executor |
| Single-Prompt baseline | Same Provider, one Gateway call per stage, whole Snapshot in one prompt |
| Provider swap | Same cases through two or more Providers, with paired differences |
| Replay integrity | Replay of stored outputs: zero Gateway calls, identical outputs |
| Confidence intervals | Patient-level bootstrap, 95%, seeded |

### Arms and comparisons

An *arm* is one mode run with one Provider, named `graph:<provider>` or `single-prompt:<provider>`.

- `--mode graph`: Compiler and Executor from `medx_graph`, with the Provider filling Reader: Text and
  Reasoning: department. Red-flag and Pharma are the rules handlers, as in production. The Output Store is on, so
  T3 reuses the Reader: Text result that T1 already made for the same encounter (`--no-cache` turns this off).
- `--mode single-prompt`: for each labelled stage, one `Gateway.structured()` call. The prompt holds every Snapshot
  item rendered with the same `render_inputs()` the nodes use. The model answers in the contract's own output
  types (department, red flags by rule id, medication issues, or `AbstainResponse`). It lists the same rule ids
  that the rules code uses, so red-flag scores are comparable. There is no hard Abstention rule and no
  Red-flag rule engine: that is the point of the baseline. One repair attempt is allowed (`max_calls=2`).
- `--mode both` (default) runs both.

Comparison tables in the report: Single-Prompt vs Case Graph for each Provider, and, when `--provider` is given
more than once, the first Provider vs each other one in each mode (the Provider swap). A difference is
`b minus a` and has its own paired bootstrap CI (the same resamples for both arms).

## Case file

JSONL: one patient per line. Blank lines are skipped. Errors name the file and line. `patient_id` must be unique.
Defined in `src/medx_eval/cases.py` (`EvalCase`, `Gold`).

| Field | Meaning |
|---|---|
| `patient_id`, `encounter_id` | Required. Every item must belong to this patient |
| `assessment_time` | The Snapshot time. An item that became available after it is refused (time leakage) |
| `items` | List of `PatientDataItem`, exactly as in `medx_contracts` (discriminated by `data_type`) |
| `gold.departments` | Accepted department codes. The first is the main one. Normalised: lower case, spaces and hyphens become `_` |
| `gold.abstain` | `true` if the system should abstain on T1. Not allowed together with `departments` |
| `gold.red_flags` | Rule ids that should fire, e.g. `vitals.spo2_lt_90`. `[]` means "none should fire". Leave it out to skip scoring Red-flag for this patient |
| `gold.medication_issues` | `MedicationIssueType` values that should be found, repeated if found twice. `[]` means "none". Leave it out to skip T3 |

A stage runs only if the case labels it: T1 if `departments` or `abstain` or `red_flags` is given, T3 if
`medication_issues` is given. A T3 case needs a new medication order in the Snapshot.

Abbreviated example (one line in the file):

```json
{"patient_id": "p-eval-003", "encounter_id": "e-p-eval-003", "assessment_time": "2026-12-01T10:00:00+07:00",
 "items": [
  {"data_type": "ClinicalText", "item_id": "p-eval-003-intake", "patient_id": "p-eval-003",
   "encounter_id": "e-p-eval-003", "event_time": "2026-12-01T09:00:00+07:00",
   "available_at": "2026-12-01T09:08:00+07:00", "source": {"kind": "voice_agent"},
   "data_policy": "external_allowed", "kind": "intake_conversation", "language": "th",
   "text": "patient: เจ็บคอ กลืนเจ็บ มา 3 วัน",
   "utterances": [{"speaker": "patient", "text": "เจ็บคอ กลืนเจ็บ มา 3 วัน", "start_s": 0, "end_s": 3}],
   "extracted": {"chief_complaint": "เจ็บคอ", "symptoms": ["sore throat"]}},
  {"data_type": "Vitals", "item_id": "p-eval-003-vitals", "patient_id": "p-eval-003",
   "encounter_id": "e-p-eval-003", "available_at": "2026-12-01T09:04:00+07:00",
   "source": {"kind": "staff_entry"}, "data_policy": "external_allowed",
   "heart_rate": 78, "sbp": 118, "dbp": 76, "resp_rate": 16, "temp_c": 36.9, "spo2": 99}],
 "gold": {"departments": ["ent"], "red_flags": []}}
```

`tests/fixtures/cases.jsonl` has 12 hand-written synthetic cases (no real or MIMIC data): eight departments
(emergency, internal medicine, surgery, orthopedics, pediatrics, obstetrics and gynecology, ENT, neurology), three
Red-flag cases (chest pain with tachycardia, hypoxia with NEWS2 of 7 or more, bleeding with shock index of 1 or
more), a penicillin allergy conflict, a duplicate NSAID, a clean medication order, and one case with no intake that
must abstain. The gold red flags are the rule ids that the current rule set (`synthetic-0.5`) fires on those
inputs. If the rules change, the fixture test will show it.

## CLI

```
python -m medx_eval run --cases FILE --providers FILE --out DIR
    [--mode graph|single-prompt|both]   default both
    [--provider NAME ...]               repeat for a Provider swap; the first is the reference.
                                        default: the first own-model Provider that serves T1
    [--limit N] [--seed N]              first N cases; bootstrap seed (default 0)
    [--n-boot N]                        resamples (default 1000; 0 gives values without intervals)
    [--concurrency N]                   patients in flight (default 1)
    [--no-replay] [--no-cache]
```

Exit code: 0 on success, 1 for a bad argument or Provider, 2 if the Replay check failed.

Outputs in `--out`:

- `results.json`: label, config (versions, seed), per arm every metric as `{value, ci_lo, ci_hi}` plus the raw
  counts, and the comparisons.
- `results.md`: the Markdown tables (arms, metrics by stage, one section per comparison).
- `outcomes.jsonl`: one row per patient and arm (what the system said, calls, seconds, failures). Use it to look at
  individual errors.
- `gateway-calls.jsonl`: the Gateway's own call log for the run.

## Metrics

A metric is a ratio of sums of per-patient counts, so the bootstrap can resample patients cheaply. A metric whose
denominator is zero is `n/a`. All of these are for patients whose case labels the stage.

**T1 department**

- `department.accuracy`: right / answered. A prediction is right if it is one of `gold.departments`.
- `department.accuracy_incl_abstain`: right / all labelled patients. An abstention or a failed run counts as wrong.
- `department.macro_f1`, `department.f1.<label>`: F1 per department, averaged over departments that appear in the
  gold or in a prediction. A right prediction is a true positive for the main gold department.

**Abstention**

- `abstention.coverage`: answered / all T1 cases. A failed run counts as not answered.
- `abstention.accuracy_on_answered`: right / answered, over patients that have a gold department or should abstain
  (answering a case that should abstain is wrong).
- `abstention.recall`: abstained / cases that should abstain.
- `abstention.false_abstention_rate`: abstained / cases that should have been answered.
- `t1.failure_rate`: runs that produced neither an answer nor an Abstention (model or validation failure).

**Red-flag** (the safety metric). A flag is a rule id that is not a `coverage.*` info Alert.

- `red_flag.recall`, `red_flag.precision`: over all gold flags and all raised flags.
- `red_flag.patient_recall`: patients with gold flags where every gold flag was found.
- `red_flag.recall.<flag>`, `red_flag.precision.<flag>`: per rule id.

**T3 Pharma issues**: multiset counts per `MedicationIssueType`. `not_checked` is coverage and is never scored.

- `pharma.recall`, `pharma.precision`, `pharma.recall.<type>`, `pharma.precision.<type>`, `pharma.failure_rate`.

**Cost**

- `cost.model_calls_per_patient`: Gateway calls (from the call ids on each node run; a cache hit has none).
- `cost.wall_time_s_per_patient`: seconds spent executing the graphs or calling the model (not Replay).

**Replay** (Case Graph arm only)

- `replay.zero_call_rate`: replayed graphs that made zero Gateway calls.
- `replay.exact_rate`: replayed graphs whose node outputs equal the first run, ignoring ids and timestamps.

Replay recompiles each finished graph under a new id in the same Output Store and executes it with a model port
that fails if it is called. Every node must come back `CACHED`.

### Bootstrap

Resample patients with replacement (not items), `--n-boot` times, seeded by `--seed`; percentile 95% interval.
Every arm uses the same resamples, so a difference between arms has a proper paired interval. Same seed and same
data give the same intervals.

## What the runner does not do

- **T2 care** is not scored. There is no gold label for it yet.
- **Case Graph Pharma** uses the bundled synthetic drug dictionary. The CLI does not load the TMT, FEST and
  DDInter reference data, because `load_pharmacy` lives in the backend. `GraphArm(registry_kwargs={"catalogue": ...,
  "fest": ..., "ddinter": ...})` takes them from Python. The Single-Prompt baseline has no reference data at all.
- **Wall time per patient** is a clean latency only at `--concurrency 1`. With more patients in flight it includes
  waiting for the Provider's limits.
- **Images** are not sent to the baseline (text only), and the Case Graph arm only fills the two text model slots.
- **Failed or partial graphs** are not cached by design, so they are left out of the Replay check and counted in
  the failure rates.
- **Gold labels from the fixture are for tests only.** They prove the runner works, not that the model does.

## To run it on the real synthetic data with a real Provider

1. Write an adapter that turns the 30k synthetic cases into this JSONL (a small script outside this package; it is
   the only piece that needs the real files). Keep `data_policy` right on every item. Synthetic items can be
   `external_allowed`; anything from MIMIC must be `local_only` and will only go to Providers on the allowlist.
2. Put the Provider in a Providers file (`gateway/src/medx_gateway/providers.json` format) and set its
   `MEDX_GATEWAY_*` variables and allowlists in `.env`, as for the demo.
   The fine-tuned model is a new entry. For a Provider swap, list both entries.
3. Run the command above, with `--provider base-model --provider finetuned` for a swap.
4. Keep `--seed` and the cases file with the results. Report the numbers as System Evaluation until an expert has
   reviewed outputs.
