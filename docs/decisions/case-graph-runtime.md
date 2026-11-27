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
7. **Red-flag never waits on a model.** It reads raw vitals, the rules Readers, and (from 25 Nov 2026, contract 1.6.0) the encounter's raw chief complaint and intake conversation, never a model's extraction. With no vitals it still runs, raises a coverage alert, and the checkpoint opens. If the Red-flag handler itself fails, the graph fails closed.
8. **Providers are pinned.** A compiled graph names each model Provider's revision and effective settings (prompt revision, sampling, `extra_body`). The Gateway refuses a ref that doesn't match what it serves, so Replay can't run under the wrong CacheKey.
9. **The cache stays inside one encounter.** No cache for graphs without an encounter. A result built after any failure upstream is never cached. Experiment graphs are never a cache hit for live graphs.
10. **Retries.** Only temporary errors retry. The Gateway's one repair attempt counts toward the call budget (`max_calls`), so a retry can't spend a second repair.
11. **Regenerate appends a child graph marked as an experiment.** It uses the profile's approved Provider settings as they are, and refuses a parent the Compiler didn't build. Experiment graphs send no live events and stay out of the queue, timeline, confirmation log and live Snapshots.
12. **Data policy is enforced at every network edge.** The Gateway sends `local_only` data only to Providers on `MEDX_GATEWAY_LOCAL_ONLY_ALLOWLIST` (empty means nothing goes out). The voice worker refuses a `local_only` session unless its LiveKit and backend URLs are on `MEDX_VOICE_LOCAL_ONLY_ALLOWLIST`. Paxa (external speech) is used only when the patient has the internal `external_speech_ok` flag, `MEDX_VOICE_EXTERNAL_SPEECH=true`, and the environment is dev or staging. The `synthetic` flag alone never authorises egress.
13. **Imaging.** A team-hosted specialist Provider returns Findings for a 2D CXR. CT/MRI (3D) run as `unsupported` until a compatible Provider exists.
14. **Rules are versioned; Red-flag and lab rules are synthetic.** Red-flag rules (`synthetic-0.3`: vital-sign thresholds, a shock index and Thai/English symptom phrases, with a relative's turn read as describing the patient from 0.3 on 26 Nov 2026, and siblings, mixed-language cues, more denial forms and lexicon additions from 0.4 on 27 Nov 2026; graphs pinned to `synthetic-0.1`, `0.2` or `0.3` still run that rule set unchanged) and lab ranges are labelled "synthetic, not clinically validated" with a version in the CacheKey, until the clinical advisor approves real ones. Updated 25 Nov 2026: the Pharma Agent screens against real reference data kept on our machines (TMT release TMTRF20261116, FEST prescriber archive 2.5.1 and the DDInter 2.0 public export; see [TMT reconciliation](../tmt-reconciliation.md) and DESIGN.md C10), pinned in its Provider revision. Its output still needs pharmacist validation. The small `pharma_rules synthetic-0.1` dictionary is only the fallback when that data isn't installed.
15. **Voice sessions.** Creating a session queues a LiveKit dispatch in the same transaction (outbox). The worker reads the session from the backend, claims it, and only then joins. Writes must carry the claim's generation and come from the same service account. Finalize saves the intake, queues its graph and completes the session in one transaction. A sweep fails sessions stuck in `extracting`. Updated 20 Nov 2026: the outbox makes the room (CreateRoom) before the dispatch, and livekit-server has room auto-create off. A `local_only` session is created, dispatched and given tokens only if both LiveKit URLs are on `MEDX_VOICE_LOCAL_ONLY_ALLOWLIST`, the list the worker checks too. The session keeps the patient's encounter at creation, and finalize stamps it on the intake, so the intake compiles into the same graph as the visit's vitals. The worker stays in the room until finalize is done, and bounds extraction by the backend's `extracting_deadline`.

## Decided 18 Nov 2026 (with Codex gpt-6.2-sol)

16. **T3 starts on the doctor's new order alone.** It doesn't wait for an in-app T2 decision: T2 needs test results, so a hard gate would block the pharmacist when there is no T2. The demo still runs T2 before T3, as in the proposal. Whether every order must have a recorded T2 review is a team question.
17. **Dispensed lists stay context only.** The proposal scopes T3 to review before dispensing. A comparison after dispensing would be a separate feature, if the pharmacist wants one.
18. **Paxa uses `paxa-tts-flash-v2` with the female voice `nomyen`** (Wan's choice), for synthetic patients in dev/staging only. The voice matches the fixed prompts' female register (ดิฉัน / ค่ะ); the earlier default `khanomkrok` is male. Change it with `MEDX_VOICE_PAXA_VOICE`.
19. **Additive contract changes proposed on 18 Nov:**
    - `IntakeFields.severity: str | None` and `field_status: dict[field, "stated" | "none" | "uncertain" | "missing" | "partly_stated"] | None` remain planned;
    - `MedicationIssueType.NOT_CHECKED` for the Pharma coverage rules (`pharma.not_in_dictionary*`, `identity_unclear`, `allergy_not_in_dictionary`, `intake_missing`, `dose_not_compared`, `dose_unchecked`), instead of borrowing `omission`;
    - `conflicting_sources` documented as input ids (list item ids and Findings output ids);
    - `MedicationList.supersedes_item_id: str | None`: a replaced new-order list drops out of T3;
    - Regenerate's OpenAPI entry becomes 201 `GraphSummary` / 422 `Problem`, not 501 (done early, in 1.1.1).

    New fields that are null are left out of hashes, so old Snapshots and retries still match.

## Production review, 20 Nov 2026 (Codex gpt-6.2-sol, high)

Wan asked for a review "as an engineer in prod" of the whole system, a check of the LiveKit worker against the LiveKit docs, and a list of backend work the design needs.

20. **The Gateway isn't tied to two models.** Providers are entries in a JSON file (`gateway/src/medx_gateway/providers.json`, or `MEDX_GATEWAY_PROVIDERS_FILE`), with `${VAR}` for URLs, models and revisions and `api_key_env` naming the key's variable. Adding Gemma 4 31B or our LoRA is a new entry. The default file reads the same `MEDX_GATEWAY_QWEN_*` / `GEMMA_*` variables as before.
21. **No silent rules-only mode.** A Gateway that can't be built stops the backend, and so does no Provider for Reader: Text and both Reasoning tasks (dev logs a warning instead). `MEDX_RUNTIME_RULES_ONLY=true` runs without models on purpose. `/health/ready` reports `runtime`: `models`, `rules_only`, `missing_models` or `off`.
22. **A graph with no vitals is valid.** `check_graph()` no longer rejects Red-flag with no input: it raises its coverage Alert. So T3 on a new order alone compiles, and an Ablation may remove the vitals Reader (contract 1.1.1).
23. **A file can't lose its `local_only` policy.** An item that references an uploaded file must be `local_only` if any earlier item with that file is (422 `file_policy_downgrade`). Checked under the patient's write lock.
24. **Compile failures are visible.** `GET /graphs/{graph_id}` for the id `ItemCreated` returned answers 404 `compile_failed` with the reasons, or `graph_pending` while it waits. There is still no push event for it (contract).
25. **Critical Red-flag Alerts reach the queue early.** `/queue` counts critical Alerts of graphs still running, so the patient moves up before slower model nodes finish and the checkpoint opens. Updated 25 Nov 2026: each critical rule counts once per visit, since two graphs of one encounter read the same items, and a running graph's cached Red-flag Alerts count too (found through the node run's output ids).
26. **Voice and LiveKit**: see `voice/README.md`, review notes (egress allowlist, encounter id, extraction outliving room teardown, `ListDispatch` on a missing room, no room auto-create, microphone-only publishing).

Skipped: rewriting the voice-session migration as a new one. It was edited in place, but that version was never pushed; only a local dev database has it (reset: `cd backend && uv run alembic downgrade 1d8c618f7341 && uv run alembic upgrade head`).

Backend work without a card got one: S2-R67, the Case Graph evaluation runner. The rest fits existing cards; their Notes say what is left (S1-R57 staging smoke test, S1-R63, S1-R70 call-log export and cost, S2-R45 read auditing).

## Still open

- Whether every new order needs a recorded in-app T2 review, even in an encounter with no test results.
- Whether the pharmacist wants a separate comparison after dispensing, and what it should flag.
- Which Red-flag rules, department labels, lab ranges and Pharma rules the team approves for the demo.
- Red-flag reading raw ClinicalText (contract 1.6.0, 25 Nov 2026) goes beyond the proposal's node table, which lists Findings and Vitals as Red-flag's inputs. The team should confirm this as the answer to D16, and the clinical advisor should review the symptom lexicon and severities.
- Contract 1.2.0 supports explicit new-order replacement in the same encounter. Earlier graph
  snapshots retain their original orders and decisions.
- A staging-profile run on 23 Nov 2026 (`outputs/medx-livekit-acceptance-20261123/` in the shared workspace) used live LiveKit v1.13.11 with auto-create off, Chrome, and Paxa STT/TTS. It verified the token after claim, UDP media, the room staying open for extraction after the browser left, `canPublishSources` refusing a camera, room cleanup, the unclaimed-dispatch timeout and finalize replay. Extraction and graph models were a local fixture. Still open: Typhoon and OpenThai, live-model extraction, what `ListDispatch` answers for a room never made (the worker treats only Twirp `not_found` as empty and checks `ListRooms` otherwise), and remote media from a separate device through `LIVEKIT_NODE_IP` (docs/staging.md has the smoke test).
