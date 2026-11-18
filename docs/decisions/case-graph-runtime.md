# Case Graph runtime: how graphs are compiled, run and reviewed

Date: 18 Nov 2026. Owners: Nui and Wan (Case Graph core and Gateway). Designed with Codex gpt-6.2-sol, then built and reviewed in rounds (graph, gateway, backend wiring, voice). The code is the detail; this page is the why.

## Where the pieces live

| Piece | Where |
|---|---|
| Compiler, Executor, node handlers, `RunStore` / `ModelPort` protocols | `graph/` (`medx_graph`), no I/O of its own |
| Model Gateway: Providers, data policy, call log | `gateway/` (`medx_gateway`) |
| Compile jobs, runner, Postgres `RunStore`, Postgres call log, voice lifecycle | `backend/src/medx_backend/runtime/`, `api/voice.py` |
| Voice Agent worker | `voice/` (`medx_voice`) |

## Decisions

1. **Compiler and Executor run in the backend process; Postgres is the handoff.** A saved item writes a compile job in the same transaction. `compile_trigger` is only a wake-up hint, and a periodic scan finds missed work. A crash between the item commit and the hint can't lose a compile.
2. **Each Human Checkpoint ends its stage.** T1 (nurse), T2 (doctor) and T3 (pharmacist) are separate graphs. A decision completes the graph and saves a ConfirmedResult; later data starts a new graph. A pending earlier checkpoint stays in its reviewer's queue.
3. **Stage triggers.** Intake text or vitals start T1. Labs or imaging start T2. A new-order medication list starts T3 (whether that order must follow an in-app T2 decision is still a team question).
4. **Snapshot cutoff by write order, not wall clock.** Writes for one patient are serialised with a per-patient lock and numbered (`data_items.seq`). A job stores its trigger's number, and its Snapshot holds only items up to that number. A job waits for the same patient's earlier jobs.
5. **Leases with fenced writes.** A worker claims a graph with a lease row and renews it while running. Every write checks the lease token and expiry in the same transaction, using the database clock. A periodic scan takes back expired leases. A model call may be sent again after a crash (at-least-once); the call log records both.
6. **Abstention has two layers.** Hard: `rule_abstention()` stops the call when a task's required data didn't reach the node (DESIGN.md C2). Soft: the model may reply "abstain" when the data is there but doesn't support an answer (R24 B3, `model_io.py` behaviour 3). On 18 Nov 2026 we briefly rejected model abstention; that read C2 too broadly and was reverted. The Gateway keeps a strict option (`allow_abstain=False`), off by default.
7. **Red-flag never waits on a model.** It reads raw vitals and the rules Readers only. With no vitals it still runs, raises a coverage alert, and the checkpoint opens. If the Red-flag handler itself fails, the graph fails closed.
8. **Providers are pinned.** A compiled graph names each model Provider's revision and effective settings (prompt revision, sampling, `extra_body`). The Gateway refuses a ref that doesn't match what it serves, so Replay can't run under the wrong CacheKey.
9. **The cache stays inside one encounter.** No cache for graphs without an encounter. A result built after any failure upstream is never cached. Experiment graphs are never a cache hit for live graphs.
10. **Retries.** Only temporary errors retry. The Gateway's one repair attempt counts toward the call budget (`max_calls`), so a retry can't spend a second repair.
11. **Regenerate appends a child graph marked as an experiment.** It uses the profile's approved Provider settings as they are, and refuses a parent the Compiler didn't build. Experiment graphs send no live events and stay out of the queue, timeline, confirmation log and live Snapshots.
12. **Data policy is enforced at every network edge.** The Gateway sends `local_only` data only to Providers on `MEDX_GATEWAY_LOCAL_ONLY_ALLOWLIST` (empty means nothing goes out). The voice worker refuses a `local_only` session unless its LiveKit and backend URLs are on `MEDX_VOICE_LOCAL_ONLY_ALLOWLIST`. Paxa (external speech) is used only when the patient has the internal `external_speech_ok` flag, `MEDX_VOICE_EXTERNAL_SPEECH=true`, and the environment is dev or staging. The `synthetic` flag alone never authorises egress.
13. **Imaging.** A team-hosted specialist Provider returns Findings for a 2D CXR. CT/MRI (3D) run as `unsupported` until a compatible Provider exists.
14. **Rules are synthetic and versioned.** Red-flag rules, lab ranges and the Pharma dictionary are labelled "synthetic, not clinically validated" with a version in the CacheKey, until the clinical advisor approves real ones.
15. **Voice sessions.** Creating a session queues a LiveKit dispatch in the same transaction (outbox). The worker reads the session from the backend, claims it, and only then joins. Writes must carry the claim's generation and come from the same service account. Finalize saves the intake, queues its graph and completes the session in one transaction. A sweep fails sessions stuck in `extracting`.

## Decided 18 Nov 2026 (with Codex gpt-6.2-sol)

16. **T3 starts on the doctor's new order alone.** It doesn't wait for an in-app T2 decision: T2 needs test results, so a hard gate would block the pharmacist when there is no T2. The demo still runs T2 before T3, as in the proposal. Whether every order must have a recorded T2 review is a team question.
17. **Dispensed lists stay context only.** The proposal scopes T3 to review before dispensing. A comparison after dispensing would be a separate feature, if the pharmacist wants one.
18. **Paxa stays on `paxa-tts-flash-v1`** for synthetic patients in dev/staging. The fixed prompts use the female register (ดิฉัน / ค่ะ) and `khanomkrok` is a male voice. Either try a female voice (e.g. `nomyen`, set with `MEDX_VOICE_PAXA_VOICE`) or rewrite the prompts. Try Flash v2 only if synthetic Thai-English prompts mispronounce.
19. **Contract 1.2.0 (additive), planned next:**
    - `IntakeFields.severity: str | None` and `field_status: dict[field, "stated" | "none" | "uncertain" | "missing" | "partly_stated"] | None`, filled by the voice worker;
    - `MedicationIssueType.NOT_CHECKED` for the Pharma coverage rules (`pharma.not_in_dictionary*`, `identity_unclear`, `allergy_not_in_dictionary`, `intake_missing`, `dose_not_compared`, `dose_unchecked`), instead of borrowing `omission`;
    - `conflicting_sources` documented as input ids (list item ids and Findings output ids);
    - `MedicationList.supersedes_item_id: str | None`: a replaced new-order list drops out of T3;
    - Regenerate's OpenAPI entry becomes 201 `GraphSummary` / 422 `Problem`, not 501.

    New fields that are null are left out of hashes, so old Snapshots and retries still match.

## Still open

- Whether every new order needs a recorded in-app T2 review, even in an encounter with no test results.
- Whether the pharmacist wants a separate comparison after dispensing, and what it should flag.
- Which Red-flag rules, department labels, lab ranges and Pharma rules the team approves for the demo.
- Until 1.2.0 lands: a replaced order still counts in T3, an earlier order's issues show again at the next T3 checkpoint, and the contract still documents Regenerate as 501 (the backend returns 201 / 422).
- Not yet run against a live LiveKit server, Typhoon, OpenThai or Paxa. In particular, check what LiveKit returns for `ListDispatch` on a missing room (the source says `not_found`; the routing layer may answer differently).
