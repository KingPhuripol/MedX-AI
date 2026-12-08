# MedX Voice Agent worker (`medx_voice`)

The Voice Agent (S1-R33) runs the patient intake conversation in a LiveKit room, fills the contract's `IntakeFields` (DESIGN.md C3), saves the conversation as a `ClinicalText` and moves the voice session along its lifecycle (C7). It is a LiveKit Agents worker. Speech choices follow [docs/decisions/R32-asr-tts.md](../docs/decisions/R32-asr-tts.md); libraries follow [docs/decisions/stack.md](../docs/decisions/stack.md).

**Status:** first version, 18 Nov 2026, reworked the same day after two Codex reviews (see "Review findings, 18 Nov 2026"), and again on 20 Nov 2026 after a third (see "Review findings, 20 Nov 2026"). Unit tests use fakes. On 23 Nov 2026 it ran against a live LiveKit server, live Paxa speech and the real backend in a staging-profile test (see "Not verified yet"); Typhoon and live-model extraction have not run yet.

## The data-policy rule

- A session's data policy comes from the backend's session record (`read_session`), never from the dispatch. **No policy means `local_only`.**
- **Paxa (STT or TTS) is used only for `external_allowed` sessions** (synthetic role-play). A `local_only` session never sends audio or text to Paxa. This is checked in three places: the worker never builds a Paxa client for it (`worker.make_paxa`), the STT/TTS choice leaves Paxa out (`make_stt` refuses, `make_tts` skips it), and `PaxaClient` refuses on construction and again on every request.
- **Any network ASR** (OpenThai's server) gets `local_only` audio only if its URL is on `MEDX_VOICE_LOCAL_ONLY_ALLOWLIST`. Empty list: none does (fail closed). Checked when the STT is built and again before each stream. Redirects are refused and no proxy is used.
- **LiveKit and the backend are egress too.** The room carries the patient's audio and the backend gets the transcript. A `local_only` session runs only if every LiveKit URL the job uses (the room connection the server hands the job, and the server API URL, `LIVEKIT_URL`) and the backend base URL (`MEDX_VOICE_BACKEND_URL`) are on `MEDX_VOICE_LOCAL_ONLY_ALLOWLIST`. Otherwise the job exits right after reading the record: no claim, no join, no status change, nothing written (`livekit_url_not_allowlisted`, `backend_url_not_allowlisted`). A URL the worker can't determine counts as not allowed. **Hosted LiveKit Cloud must never carry `local_only` audio**: don't put a `*.livekit.cloud` URL on the allowlist; use it only for synthetic `external_allowed` sessions.
- **The backend checks the same list** (`MEDX_VOICE_LOCAL_ONLY_ALLOWLIST`, one setting for both). The browser publishes the patient's microphone to the LiveKit URL the backend returns (`server_url`), so for a `local_only` session the backend refuses to create the session, send the dispatch or mint any token (409 `livekit_not_allowlisted`) unless that URL and its own server API URL (`MEDX_LIVEKIT_INTERNAL_URL`) are both on the list. Without LiveKit (fake dev tokens) nothing leaves the backend, so dev keeps working.
- Extraction goes through the Model Gateway with the session's policy, so `local_only` text only reaches an own-model Provider on the Gateway's local-only allowlist. If the Gateway refuses, the transcript is still saved and every field is flagged.
- The saved `ClinicalText` carries the session's policy explicitly. (Voice Agent items would otherwise default to `external_allowed`, C9.)
- Synthetic data only until a hospital data agreement exists (AGENTS.md hard rule 1).

## Layout

| File | What it does |
|---|---|
| `config.py` | `VoiceSettings` (`MEDX_VOICE_*`, plus `PAXA_API_KEY`) and `LiveKitSettings` (`MEDX_LIVEKIT_*`), pydantic-settings. Keys are `SecretStr`; an empty variable counts as unset |
| `policy.py` | `DispatchInfo` (the dispatch metadata: the session id only), `SessionRecord` (the backend's token-free record), `authorize`, `require_external` |
| `backend_client.py` | `SessionBackend`, the Protocol of backend calls the worker needs, and `BackendClient`, its HTTP implementation, with idempotent retries |
| `session.py` | `run_job` (read, authorize, claim, then join) and `IntakeSession` (conversation, expiry, disconnect, deadline drain, `extracting`, finalize). Independent of LiveKit |
| `worker.py` | LiveKit wiring: explicit dispatch (`agent_name`), `request`, `entrypoint`, `LiveKitJob` (connect after the claim), `LiveKitTransport` (the named speaker's audio or typed answers, transcript data messages, closing the room), `prewarm`, the startup check |
| `intake.py` | Rules-first dialogue (`Dialogue`), the transcript (`Said`), the extraction schema, `extract()` through the Gateway, the grounding rules, the claims for the meaning check, the fallback |
| `meaning.py` | The meaning check: a second Gateway call answers affirmed / denied / unsure / not said for each grounded value; only affirmed is kept |
| `speech.py` | `SpeechToText` protocol and the adapters: typed text (default), Typhoon in-process, OpenThai streaming server client, Paxa per utterance; `ChunkedSTT` with an energy VAD; GPU selection; the startup check |
| `tts.py` | Paxa TTS (streamed MP3 decoded with PyAV), pre-recorded prompt files, text-only; `Speaker` tries them in order |
| `paxa.py` | The Paxa HTTP client (policy check on every call, https host allowlist, key only in the header, no redirects) |
| `terms.py` | Thai-script English terms back to English (CT, X-ray, MRI, ECG, paracetamol...), keeping the original |
| `correction.py` | ASR correction before extraction: the model proposes fixes for misheard medicine names, rules decide, and extraction reads a corrected copy |
| `vocabulary.py` | The names correction may write: terms.py's list plus about 90 common drugs and allergens, with Thai spellings we wrote (not from TMT) |
| `prompts/` | `manifest.json` (one entry per fixed line of the script) and `audio/` (git-ignored; no audio is committed) |

## Backend endpoints

The backend has these endpoints (`backend/src/medx_backend/api/voice.py`, `docs/api/README.md`). They are internal: left out of the OpenAPI document. The worker's service token (`voice_agent`) needs the scope `voice_sessions:write`, and `items:voice` for finalize. `SessionBackend` in `backend_client.py` is the Protocol, `BackendClient` the HTTP implementation. `backend/tests/test_voice_worker_contract.py` runs the real client against the real backend app; `tests/conftest.py::FakeBackend` is the fake used by the worker tests.

| Call | Endpoint | Body -> reply, errors |
|---|---|---|
| `read_session` | `GET /internal/voice/sessions/{id}` | -> `session_id`, `patient_id`, `status`, `data_policy`, `expires_at`, `room`, `speaker_identity`, `generation`, `extracting_deadline`, `language`, `mode`, `encounter_id`; never a token. 404 if unknown |
| `claim` | `POST .../{id}/claim` | `{worker_id}` -> `{generation}`. The same worker again gets the same generation. 409 `already_claimed` (another worker), 409 `session_not_active` |
| `extracting` | `POST .../{id}/status` | `{status: "extracting", generation, usage?}` -> the `VoiceSession`. 409 `stale_generation`, 409 `bad_transition` |
| `fail` | `POST .../{id}/status` | `{status: "failed", generation, error, usage?}` (the client sends `error`; `code` is also accepted) -> the `VoiceSession`. `POST .../{id}/fail {generation, code, usage?}` does the same |
| `finalize` | `POST .../{id}/finalize` | `{generation, item, usage?}` -> `{session_id, status, item_id, result_item_id, graph_id}`. One transaction saves the ClinicalText (with the session's `encounter_id` stamped on it), enqueues its graph and completes the session. A repeat (same item id and content; `available_at` and `event_time` are ignored) returns the same result. 409 `stale_generation`, 409 `bad_transition`, 422 `wrong_session`, 422 `wrong_patient`, 422 `wrong_encounter` |

- `usage` is optional on every write: `audio_seconds`, `asr_seconds`, `llm_tokens_in`, `llm_tokens_out`, `tts_characters`, `asr_model`, `llm_model`, `tts_model`. Unknown keys and negative numbers are 422.
- **Lease.** `claim` returns a generation; every later write carries it, and a wrong one is 409 `stale_generation`. The backend sets a deadline on `extracting` and fails the session when it passes.
- **Stored policy.** `data_policy` is `local_only` unless the patient is synthetic, `MEDX_VOICE_EXTERNAL_SPEECH` is on and the environment is dev or staging. The saved item may be stricter than the session, never less strict.
- **Dispatch carries only the session id.** The backend's outbox first makes the room (`CreateRoom`; livekit-server runs with room auto-create off, so nothing else can), then sends `CreateAgentDispatch(agent_name="medx-intake", room="medx-voice-<session_id>", metadata='{"session_id": "vs-..."}')`. Any other key in the metadata is ignored.
- **Encounter.** The backend stores the patient's encounter on the session when it is created and returns it as `encounter_id`. The worker puts it on the ClinicalText, and finalize stamps it too, so the intake lands in the same T1 graph as the visit's vitals (the Compiler reads one encounter only).
- **`speaker_identity` comes from the backend:** the LiveKit identity it puts in the patient's join token. That token may publish only a microphone (`canPublishSources: ["microphone"]`) and data (typed answers); observers' tokens are subscribe-only. The worker takes audio (and typed answers) from that identity only, and refuses to start if the record has none.
- Error codes the worker sends with `fail`: `patient_not_joined`, `no_patient_speech`, `patient_left_silent`, `stt_unavailable`, `paxa_url_refused`, `worker_start_error`, `worker_error`.

## How a session runs

1. Staff create a voice session. The backend makes the room and dispatches the agent with the session id only (above).
2. `request` (main process) accepts the job only if the metadata names a session and the room is exactly `medx-voice-<session_id>`. No backend call, no side effect.
3. **Read and authorize** (`run_job`). The record from `read_session` must name this room, be `active`, not expired, and have a `speaker_identity`; for a `local_only` session the LiveKit and backend URLs must be on `MEDX_VOICE_LOCAL_ONLY_ALLOWLIST` (see the data-policy rule). Otherwise the job disconnects without touching anything.
4. **Claim.** `claim` returns the lease generation. **A losing duplicate (`already_claimed`) disconnects itself and touches nothing**: it never joins, subscribes, speaks, reports or closes the room.
5. **Join.** Only now: connect with `SUBSCRIBE_NONE`, subscribe to exactly one track, the speaker's microphone (screen-share audio or a second audio track is ignored; if the microphone is unpublished or the patient leaves, the next one they publish is taken), and start the ASR. The transport's cleanup (stop the ASR, clear queued agent audio, close the AudioSource) is also a job shutdown callback, so it runs however the job ends. If the STT may not serve the session (e.g. `local_only` and OpenThai not allowlisted), report `failed` (`stt_unavailable`) and close the room.
6. **Conversation.** The agent greets and asks the slots in order: chief complaint, onset, severity, associated symptoms, allergies, current medicines, past history. An answer that already covers a later slot (e.g. "ปวดหัวมา 3 วัน") skips it. An empty, unsure or cut-off answer gets one re-ask, then the slot is left uncertain. Limits: `MEDX_VOICE_MAX_TURNS` (12) questions and `MEDX_VOICE_TIME_BUDGET_S` (480 s). With `MEDX_VOICE_QUESTION_HELP=1` the model may pick which remaining question comes next; it never writes what the agent says.
7. **Turns, partials and the deadline.** A turn ends `MEDX_VOICE_TURN_SILENCE_S` after the last final. At the per-turn timeout, finals already heard count as speech, and an unfinished partial is kept **only as a partial**: saved as `[partial] ...`, never evidence for a value, and not an answer (the slot is re-asked). When the time budget cancels a turn, whatever the transport still holds (queued turns, finals, the partial) is drained into the transcript the same way.
8. **Expiry.** The conversation stops `MEDX_VOICE_EXPIRY_MARGIN_S` (20 s) before `expires_at`, the agent says it's out of time, and the worker reports `extracting`. If `expires_at` passes anyway, the worker closes the room and ends the job; the backend marks the session `expired`.
9. **Disconnect.** If the patient leaves, what the STT had of the unfinished answer is kept (finals as speech, the partial marked). The worker waits `MEDX_VOICE_REJOIN_GRACE_S` (15 s) for them to come back and then asks the question again; otherwise the conversation ends with what was said. No patient speech at all ends the session `failed` with a code.
10. **Finalize.** `extracting` (with audio, ASR and TTS usage), the closing line, then the worker stops listening (the ASR task is cancelled and awaited). **The agent stays in the room** while extraction and the save run: deleting the room disconnects the job, and LiveKit Agents 1.8.11 then gives the entrypoint only about 15 s before cancelling it. Extraction goes through the Gateway, limited by the backend's `extracting_deadline` (read from the session record) minus `MEDX_VOICE_EXTRACTION_SAVE_RESERVE_S` (20 s) for the save. If time runs out, the transcript is still saved, with every field empty and `extraction_failed` and `extraction_timeout` in `missing_fields`. Then one `finalize` with the `ClinicalText` (`item_id` = `<session_id>-intake`), and only then is the room deleted. The backend makes rooms with a long `departure_timeout`, so LiveKit doesn't close a room with only the agent left in it while extraction runs. If the `extracting` reply is lost (retries run out, or `expires_at` cuts the call off), the worker re-reads the session before giving up: if the backend says `extracting` with our generation, it goes on to finalize; otherwise the transcript is discarded as before.

### Extraction rules (R24 B4: never invent a value)

The model sees the patient's turns numbered (`[P1]`, `[P2]`...; cut-off turns are labelled partial) and returns, per field, a status (`stated`, `none`, `uncertain`, `missing`) and, **for every value**, its own evidence: the turn number and the patient's exact words in that turn. Nothing is kept on the extractor's word alone. Two kinds of check decide (7 Dec 2026: meaning moved from word lists to a model).

**String checks, only for grounding** (`intake.py`):
- **One value, one quote.** Each list item and each medicine is checked on its own; one quote never authorizes a whole list. A list where only some values pass keeps those and is flagged `"<field>:uncertain"`.
- **The quote must be in the turn it names**, and that turn must be finished (never a partial). A quote the model miscopied by at most two characters ("ฉันกืน" for "ฉันกิน"), at least 8 characters long and with one best match, is re-anchored to the turn's own words; every later check, the meaning check included, reads those.
- **Numbers and units come from the quote.** Every number in a value must appear in its quote (digits, Thai digits, Thai or English number words), and the value's words must come from it (85% of its letters, in runs of 2+). A dose's numbers and unit too. If the model put the whole spoken dose in the unit ("ห้ามิลลิกรัม") it is split into 5 and มิลลิกรัม, and a misspelt unit ("มิลลิกกรัม") is read as the unit word the patient said after that amount; both are then checked like any dose. `raw_text` is the patient's quote. "I take metformin" gives `metformin` with no dose.
- **`none` must be quoted from the turn that answered that very question.** "ไม่มีค่ะ" to the symptoms question can't make allergies `none`.

**The meaning check** (`meaning.py`): every value that passed grounding becomes a claim, a plain statement with its evidence ("The patient is allergic to: aspirin", turn 1, "I am not allergic to aspirin"). A second Gateway call reads the whole conversation (staff questions included) and answers each claim `affirmed`, `denied`, `unsure` or `not_said`. **Only `affirmed` keeps a value.** This is where negation and its scope ("not allergic to aspirin, but allergic to penicillin"), hedges ("คิดว่าแพ้...", "I think..."), someone else's history ("ลูกสาวแพ้..."), which medicine a dose or frequency belongs to (each is its own claim: "Metformin 250 mg and amoxicillin 500 mg" never gives metformin 500 mg if the check says so) and whether a "no" denies the whole field (`none`) or one item are decided. No word list decides these.
- The check uses `MEDX_VOICE_MEANING_CHECK_PROVIDER` if set, else the extraction Provider. A second model makes one model's misreading less likely to get through. The Gateway applies the session's data policy to it, so a `local_only` session can't send it to an external Provider.
- If the check fails (Gateway error, or no valid verdict for every claim after the Gateway's one repair), nothing is affirmed: proposed values are left out, their fields are `uncertain`, and `meaning_check_failed` is in `missing_fields`. The nurse still gets the transcript.
- A slot with only silence can't be `stated` or `none`; a slot the patient answered at all is never relabelled `missing`.
- `uncertain` and `missing` fields stay empty and are listed in `missing_fields` as `"<field>:uncertain"` or `"<field>"`.

The dialogue still uses a short word list ("ไม่แน่ใจ", "จำไม่ได้"...) to decide whether to re-ask during the call; that only changes the next question, never what is recorded.

A malformed extraction reply (after the Gateway's one repair) or any Gateway error saves the transcript with every field empty and listed in `missing_fields`, plus `extraction_failed` (and `extraction_timeout` when the deadline ran out). The session still completes, so the nurse gets the transcript.

### ASR correction (7 Dec 2026)

Before extraction, one Gateway call (`asr_correction`, same Provider and policy as extraction, no repair) asks the model which medicine names the ASR got wrong ("med foreman", "เพนนิซินลิน"), as (turn, heard, term) with the term from `vocabulary.py`. The model sees the whole transcript, staff questions included. Rules in `correction.py` then accept a fix only if:

- the turn is finished and does not answer onset or severity;
- `heard` is in the turn on word (or Thai syllable) boundaries, in one script, and does not already contain the English term;
- `heard` has no digits, number words, negations or hedges, and is not only everyday English words ("morning", "kidney");
- `heard` is close to the term by spelling and sound (Latin) or by folded Thai spelling, of similar length, and closer than to any other term by a margin. Terms with a short sound key (codeine, sulfa) also need a close spelling;
- the corrected turn has the same numbers and negations as the turn as heard.

Extraction reads the corrected copy. **The saved transcript and utterances stay as heard**, because Red-flag reads them and no model output may reach it (AGENTS.md hard rule 3). Kept fixes go in `IntakeFields.asr_corrections` (contract 1.13.0), and the nurse's intake panel lists them under "Names corrected from speech recognition. Confirm with the patient". The step is limited to `min(MEDX_VOICE_ASR_CORRECTION_MAX_S, MEDX_VOICE_ASR_CORRECTION_SHARE × extraction budget)`; out of time or on any model problem, extraction reads the transcript as heard. Typed sessions (`MEDX_VOICE_STT=text`) skip it.

The rules cut down wrong fixes but cannot rule out a model mapping an English word to a drug that sounds like it; that is why every correction is shown to the nurse. On the 7 Dec 2026 POC clips, the rules alone (with a stand-in proposer) raised the drug and allergen names that pass the extraction rule from 35/50 to 47/50 for Pathumma, with no number or negation changed. In a live run through OpenRouter on the same clips (Qwen3.8-27B, Pathumma, with the meaning check), medicine and allergy were both right on 9 → 20 of 27 clips, and no kept fix named a drug that wasn't said; see [the ASR notes](../docs/voice-asr-notes.md).

**Transcript.** Each patient line keeps the normalised text (terms.py) and, if normalisation changed it, the ASR's original next to it, so a reviewer can audit every term substitution: `patient: แพ้ penicillin ค่ะ [ASR: แพ้เพนิซิลลินค่ะ]` in `ClinicalText.text`. `utterances[]` hold the normalised text (partials prefixed `[partial]`).

`IntakeFields` v1 has no severity field and no uncertainty marker, and the contract is not changed here. A stated severity goes into `symptoms` as `"severity: 7/10"`; see "Open points".

### Retries and repeated finalization

- The item id comes from the session id, and the item is built once. A retry after a lost response resends the same bytes, and `finalize` returns the same committed result.
- Retried: connection errors, timeouts, lost responses, 429 and 5xx (`MEDX_VOICE_HTTP_MAX_ATTEMPTS`, default 4, exponential backoff). Other 4xx are not retried.
- `IntakeSession.finalize()` can be called again: it reuses the built item and does nothing new once it has completed. A stale lease gets 409 on every write and changes nothing.

### Logs

Logs hold session ids, error codes, HTTP statuses and exception type names only. Never transcript text, never a raw exception message, never the backend's `detail`, and no tracebacks from a session crash (a traceback can carry the patient's words). A backend or Gateway `code` is logged only if it matches `^[a-z0-9_]{1,64}$`; anything else is logged as `invalid_code`.

## Run it locally

From `voice/`:

```bash
uv sync                      # base worker: LiveKit Agents, PyAV, httpx; no NeMo/torch
uvx ruff check .
uv run pytest -q             # fakes only: no network, no LiveKit, no Paxa, no model weights
```

### LiveKit dev keys

No LiveKit keys are checked in, and the `livekit` service refuses to start without them. Make a dev pair once and put it in the repo-root `.env` (git-ignored); the backend, `livekit` and the worker all read the same two variables:

```bash
# Prints two lines for .env. Never paste them in chat, docs or git.
printf 'MEDX_LIVEKIT_API_KEY=dev-%s\nMEDX_LIVEKIT_API_SECRET=%s\n' \
  "$(openssl rand -hex 6)" "$(openssl rand -base64 36 | tr -d '/+=\n')" >> .env
# The URL the browser (and a worker run on this machine) uses:
echo 'MEDX_LIVEKIT_URL=ws://localhost:7880' >> .env
```

There are two LiveKit URLs, and they are not the same:
- **`MEDX_LIVEKIT_URL`** is the browser's URL, `ws://localhost:7880` (the port compose publishes on this machine). The backend hands it to the patient's client with the join token. A worker run on this machine, outside Docker, uses it too.
- **`MEDX_LIVEKIT_INTERNAL_URL`** is the URL the backend uses for LiveKit server API calls (creating the room and the agent dispatch, deleting the room). Inside compose `localhost` is the backend's own container, so compose sets it to `http://livekit:7880` (only when `MEDX_LIVEKIT_API_KEY` is set; the backend refuses an internal URL without the key pair). It is not in `.env`. Unset, the backend calls `MEDX_LIVEKIT_URL`, which is right for a backend run outside Docker.
- The compose `voice` worker shares the `livekit` container's network and uses `ws://127.0.0.1:7880`.
- **`MEDX_VOICE_LOCAL_ONLY_ALLOWLIST`** is shared by the backend and the worker, so in compose it must list all four: `ws://localhost:7880,http://livekit:7880,ws://127.0.0.1:7880,http://backend:8000`. That is compose's default. A backend run outside Docker needs `MEDX_LIVEKIT_URL` on it (`ws://localhost:7880`), or local_only sessions get 409 `livekit_not_allowlisted`.
- Room auto-create is off in the compose `livekit` service (`LIVEKIT_CONFIG`), so a room exists only once the backend's outbox made it. `LIVEKIT_NODE_IP` (default `127.0.0.1`) is the address LiveKit advertises for media; for another machine see [docs/staging.md](../docs/staging.md).

The secret must be at least 32 characters. `docker compose config` doesn't need the keys; `docker compose up livekit` stops with a message naming them if they are missing.

### With the dev stack

```bash
# 1. LiveKit keys in .env (above). 2. Start Postgres, S3, the backend and livekit-server.
docker compose up -d --build
# 3. Make the worker's service account once; it prints the mxs_ token once. Put it in .env as
#    MEDX_VOICE_SERVICE_TOKEN (never in git or chat).
docker compose exec backend python -m medx_backend.admin create-service --name voice-1 --kind voice_agent
# 4a. Run the worker on this machine (outside Docker). local_only sessions need both URLs on the allowlist:
cd voice && MEDX_VOICE_BACKEND_URL=http://localhost:8000 \
  MEDX_VOICE_LOCAL_ONLY_ALLOWLIST=ws://localhost:7880,http://localhost:8000 uv run medx-voice dev
# 4b. ...or in compose, sharing the livekit container's network:
docker compose --profile voice up --build voice
```

The worker checks its configuration at startup (`dev`, `start`): LiveKit keys, the service token and the STT backend (e.g. `visai` without `MEDX_VOICE_VISAI_API_KEY`, or `typhoon` without the `asr` extra, stops here, not on the first call). In compose it gets only the variables listed in the `voice` service, never the whole `.env`.

The worker reads `MEDX_GATEWAY_*` for extraction, like the Gateway (see [gateway/README.md](../gateway/README.md)). `MEDX_VOICE_EXTRACTION_PROVIDER` names the Provider (default `qwen3.5-9b`), and `MEDX_VOICE_MEANING_CHECK_PROVIDER` the one for the meaning check (default: the same); for `local_only` sessions both must be own-model Providers whose base URL is on `MEDX_GATEWAY_LOCAL_ONLY_ALLOWLIST`.

## Speech to text

| `MEDX_VOICE_STT` | Model | Where it runs | Notes |
|---|---|---|---|
| `visai` (default) | VISAI OpenSpeech offline (`VISAI-AI/visai-openspeech-offline-flash-preview`), 337M FastConformer encoder with a CTC head and an attention decoder, CC-BY-SA-4.0, ONNX | VISAI's own inference server (Apache-2.0) on a machine we control: the compose service `visai-asr` (`MEDX_VOICE_VISAI_URL`, default `http://127.0.0.1:18082`; compose `http://visai-asr:8000`) | Needs `MEDX_VOICE_VISAI_API_KEY`. `local_only` sessions need the URL on `MEDX_VOICE_LOCAL_ONLY_ALLOWLIST`. No extra in the worker image |
| `text` | none | The patient's client sends typed answers as data messages on topic `medx.patient_text` (`{"text": "..."}`), from the speaker identity only | Nothing leaves the worker |
| `pathumma` | Pathumma (`nectec/Pathumma-stt-th-fastconformer-rnnt-large`), 114M FastConformer-Transducer, CC-BY-4.0 | In the worker process, like Typhoon | The pick from 7 to 8 Dec 2026. Needs the `asr` extra |
| `typhoon` | Typhoon ASR Realtime (`typhoon-ai/typhoon-asr-realtime`, formerly `scb10x/...`), 114M FastConformer-Transducer, CC-BY-4.0 | In the worker process, CPU (default) or one GPU by UUID | Needs `uv sync --extra asr` (NeMo 2.7.3 + torch). Imported lazily |
| `openthai` | `iapp/OpenThai2.0-ASR-Streaming`, 0.64B cache-aware streaming FastConformer-RNNT, OpenMDW-1.1 | Its reference server on a machine we control (`MEDX_VOICE_OPENTHAI_URL`, default `ws://127.0.0.1:18081/v1/live`) | `local_only` sessions need the URL on `MEDX_VOICE_LOCAL_ONLY_ALLOWLIST`. About 6.5 GB RAM on CPU |
| `paxa` | Paxa STT Lite (`paxa-stt-lite-v1-preview`), per utterance | Paxa's API | `external_allowed` sessions only; needs `PAXA_API_KEY` |

**VISAI (the pick since 8 Dec 2026).** On the 27 synthetic clips it found 39 of 50 drug and allergen names against Pathumma's 28, with 2% CER on Thai and mixed speech and 6% WER on English ([voice ASR notes](../docs/voice-asr-notes.md)). It is a separate server rather than in-process because the model is 3.3 GB (fp32 ONNX): one server serves every session, instead of each job process loading it. The worker is its client (`VisaiTranscriber`): `ChunkedSTT` cuts each utterance, and it goes to `POST /v1/transcribe` as WAV with `mode=decoder&decode=beam&lang=auto` (the card's Performance setup) and a Bearer key. `lang=auto` because `lang=th` made the decoder write English speech in Thai script. `MEDX_VOICE_VISAI_MODE=ctc` is the fastest setup (Flash) but found only 23 of 50 names. Redirects are refused and no proxy is used. The model's licence is CC-BY-SA-4.0: using it in a service is fine with credit ("VISAI OpenSpeech by VISAI AI"); a model fine-tuned from it must be shared under the same licence.

**Why Typhoon in-process.** Of the two local options in the brief (in-process, or a small ASR service the worker calls), in-process is simpler and keeps audio on our machines just as well: there is no extra container, port or protocol, and the audio never leaves the worker process. The model is small enough for CPU, and LiveKit Agents' `prewarm` loads it once per job process (a load failure stops the process; there is no silent fallback). LiveKit Agents would keep up to 4 warm processes in production, each loading Typhoon, so the worker sets `MEDX_VOICE_NUM_IDLE_PROCESSES` (default 1) and reports its load as running sessions / `MEDX_VOICE_MAX_JOBS` (default 2, full at 1.0). Its model card shows only file transcription, so `ChunkedSTT` streams it: an energy VAD (20 ms frames, RMS threshold `MEDX_VOICE_VAD_THRESHOLD`) cuts utterances at `MEDX_VOICE_ENDPOINT_SILENCE_S` of silence; the open utterance is re-transcribed every `MEDX_VOICE_PARTIAL_INTERVAL_S` for partials and once more for the final. Re-transcribing costs more CPU than true streaming; if that is too slow, OpenThai's server or NeMo cache-aware streaming is the next step.

**OpenThai.** Its model card runs live audio through the `serve/` FastAPI app in its repo and warns against `model.transcribe()`, so the worker is a WebSocket client of that server: it sends `{"mode": "standard", "lang": "th-TH", "latency_ms": 560}`, 16 kHz 16-bit PCM in 0.5 s chunks and `end`, and reads `partial` / `final` replies until `done`. The card doesn't spell out the reply fields, so the client reads `type` (or `event`) and `text`; check this against the server once it runs. Redirects are refused (a 3xx is an error) and no proxy is used, so audio goes to the checked URL or nowhere.

STT events carry the ASR's own text. The session applies `terms.py` (ซีที, เอ็กซ์เรย์, เอ็มอาร์ไอ, อีซีจี, พาราเซตามอล... back to English, R32 section 4) and keeps the original next to it. Add terms there as the role-play scripts find them.

### Pathumma (or Typhoon) on CPU (laptop)

Pathumma (`nectec/Pathumma-stt-th-fastconformer-rnnt-large`, CC-BY-4.0) was the ASR pick from 7 Dec 2026 until VISAI replaced it on 8 Dec (R32, [voice ASR notes](../docs/voice-asr-notes.md)). It still runs in process for a machine without the VISAI server: it writes English drug names in Latin script, where Typhoon ASR Realtime writes them as Thai-script noise. Both are NeMo FastConformer RNN-T models and run through the same code; `MEDX_VOICE_STT=typhoon` still selects Typhoon.

```bash
cd voice
uv sync --extra asr          # NeMo + torch; large download (packages, not weights)
MEDX_VOICE_STT=pathumma uv run medx-voice dev    # CPU is the default; every GPU is hidden
```

The weights (about 0.45 GB) download from Hugging Face into `HF_HOME` on the first load; in compose they go to the `voice-models` volume. Pathumma's repo holds a bare `.nemo` file that NeMo's `from_pretrained` can't load by id, so the worker downloads the repo's single `.nemo` file with `huggingface_hub` and restores from it. To use a downloaded `.nemo` file instead, set `MEDX_VOICE_PATHUMMA_MODEL` (or `MEDX_VOICE_TYPHOON_MODEL`) to its path.

### On the GPU server

Read `modelharbor-server/AGENTS.md` and `AGENT-HANDOFF.md` (shared project folder) first. **GPU 3 (`GPU-ee119897-9e3d-7c79-98dc-b21213969a90`) is off-limits under all circumstances**; use only GPU 0, 1 or 2, selected by its full physical UUID after checking it is free. CPU is enough for this model, so prefer CPU unless latency needs a GPU.

```bash
# On the server, in your own checkout. Check UUIDs and free memory first:
nvidia-smi --query-gpu=index,uuid,memory.used --format=csv,noheader
# Pick ONE allowed GPU (0, 1 or 2) by its full UUID; never GPU 3, never all GPUs.
cd voice && ~/.local/bin/uv sync --extra asr
MEDX_VOICE_STT=pathumma MEDX_VOICE_TYPHOON_DEVICE=cuda MEDX_VOICE_CUDA_UUID=<full UUID of GPU 0, 1 or 2> \
  MEDX_LIVEKIT_URL=... MEDX_VOICE_BACKEND_URL=... MEDX_VOICE_LOCAL_ONLY_ALLOWLIST=<both of those URLs> \
  ~/.local/bin/uv run medx-voice start
```

What the worker enforces (`speech.check_gpu_selection`, `speech.verify_cuda_device`):
- CPU is the default, and on CPU it sets `CUDA_VISIBLE_DEVICES=""` so no GPU is visible at all.
- `MEDX_VOICE_TYPHOON_DEVICE` (the device for either NeMo model) is `cpu` or `cuda`; ordinals (`cuda:1`) are refused.
- For `cuda`, `MEDX_VOICE_CUDA_UUID` must be one full UUID (`GPU-xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx`). Ordinals (`3`), prefixes, lists and GPU 3's UUID are refused, and so is a `CUDA_VISIBLE_DEVICES` already set to anything else.
- It then reads the GPUs' current physical indices with `nvidia-smi --query-gpu=index,uuid --format=csv,noheader` (read-only; at startup and again before setting `CUDA_VISIBLE_DEVICES`). The selected UUID must be listed exactly once, at index 0, 1 or 2. Index 3 is refused whatever its UUID, so a swapped card in slot 3 is still protected. No `nvidia-smi`, or an error from it, refuses too.
- Before torch is imported it sets `CUDA_VISIBLE_DEVICES` to that UUID. Then, before NeMo loads anything, it checks through torch that exactly one device is visible and that its UUID is the one selected; otherwise it stops.

Stop only your own worker process (Ctrl-C in its tmux pane); never use broad commands such as `pkill python`.

## Text to speech

| `MEDX_VOICE_TTS` | Engines tried, in order |
|---|---|
| `auto` (default) | Paxa (only `external_allowed` and with a key), then prompt files, then text only |
| `paxa` | Same as `auto` |
| `prompts` | Prompt files, then text only |
| `text` | Text only |

- **Paxa TTS:** `POST https://api.paxalabs.com/v1/tts` with `Authorization: Bearer $PAXA_API_KEY` and `{"text", "voice": "nomyen", "model": "paxa-tts-flash-v2", "stream": true}`. The reply is MP3, streamed. It is decoded as it arrives with **PyAV** (`av==19.0.2`, pinned in `pyproject.toml`; its wheels bundle FFmpeg's MP3 decoder), resampled to 48 kHz mono 16-bit and published as the agent's audio track. A leading ID3 tag is skipped and an unreadable frame is dropped. Model and voice: `MEDX_VOICE_PAXA_TTS_MODEL`, `MEDX_VOICE_PAXA_VOICE`.
- **Prompt files:** `prompts/manifest.json` lists every fixed line of the script (key, file, Thai text). Record the lines from the synthetic script and save them under `prompts/audio/` with those names (WAV, MP3 or Ogg; any rate). That folder is git-ignored; no audio is committed. A test checks the manifest's text matches `intake.py`.
- **Text only:** no audio. Every line, whatever speaks it, is also published as a data message on topic `medx.transcript` (`{"type": "agent", "key", "text"}`), and so are the patient's partials and finals (`patient_partial`, `patient_final`), for the dashboard.

## Paxa opt-in

1. Only for synthetic role-play sessions whose record says `"data_policy": "external_allowed"`.
2. Put `PAXA_API_KEY` in the environment (or the git-ignored `.env`). It is read from there only, kept as a `SecretStr`, sent only in the `Authorization` header, and never printed, logged or written.
3. The base URL must be `https://` on `MEDX_VOICE_PAXA_ALLOWED_HOSTS` (default `api.paxalabs.com`), on port 443, with no user info, path or query. It is checked when the client is built and before every request, so the key is never sent anywhere else. Redirects are not followed (a 3xx is an error) and environment proxies are ignored.
4. TTS uses Paxa automatically (`MEDX_VOICE_TTS=auto`). STT uses it only with `MEDX_VOICE_STT=paxa`; a `local_only` session with that setting fails with `stt_unavailable` rather than falling back silently.
5. R32: Paxa is a research-preview API with no stated retention terms. Confirm enterprise terms before any non-synthetic use.

## Settings

All optional unless marked. Names only; never commit values. An empty value counts as unset.

| Variable | Default | Meaning |
|---|---|---|
| `MEDX_VOICE_AGENT_NAME` | `medx-intake` | Explicit dispatch name |
| `MEDX_VOICE_NUM_IDLE_PROCESSES`, `MEDX_VOICE_MAX_JOBS` | 1, 2 | Warm job processes (each loads Typhoon) and sessions at once |
| `MEDX_VOICE_ROOM_PREFIX` | `medx-voice-` | Must match the backend's `room_name()` |
| `MEDX_VOICE_BACKEND_URL` | `http://localhost:8000` | |
| `MEDX_VOICE_SERVICE_TOKEN` | **required** | `mxs_...` token of a `voice_agent` service account |
| `MEDX_VOICE_MAX_TURNS`, `MEDX_VOICE_TIME_BUDGET_S` | 12, 480 | Conversation limits |
| `MEDX_VOICE_TURN_TIMEOUT_S`, `MEDX_VOICE_JOIN_TIMEOUT_S`, `MEDX_VOICE_REJOIN_GRACE_S`, `MEDX_VOICE_EXPIRY_MARGIN_S` | 25, 120, 15, 20 | Waits, in seconds |
| `MEDX_VOICE_EXTRACTION_PROVIDER` | `qwen3.5-9b` | Gateway Provider for extraction (and question help) |
| `MEDX_VOICE_MEANING_CHECK_PROVIDER` | (the extraction Provider) | Gateway Provider for the meaning check (`meaning.py`) |
| `MEDX_VOICE_EXTRACTION_SAVE_RESERVE_S`, `MEDX_VOICE_EXTRACTION_FALLBACK_S` | 20, 90 | Extraction stops this long before the backend's `extracting_deadline`; the deadline assumed (from `extracting`) if it can't be read |
| `MEDX_VOICE_ASR_CORRECTION`, `MEDX_VOICE_ASR_CORRECTION_MAX_S`, `MEDX_VOICE_ASR_CORRECTION_SHARE` | `true`, 15, 0.3 | ASR correction before extraction, and its time limit |
| `MEDX_VOICE_QUESTION_HELP` | `false` | Let the model pick the next remaining question |
| `MEDX_VOICE_STT` | `visai` | `visai` (the ASR pick), `text`, `pathumma`, `typhoon`, `openthai` or `paxa` |
| `MEDX_VOICE_VISAI_URL`, `MEDX_VOICE_VISAI_API_KEY` | `http://127.0.0.1:18082` (compose: `http://visai-asr:8000`), none | The VISAI server and its key (the server's `SPEECH_API_KEY`; compose gives both services the same one) |
| `MEDX_VOICE_VISAI_MODE`, `MEDX_VOICE_VISAI_DECODE`, `MEDX_VOICE_VISAI_LANG` | `decoder`, `beam`, `auto` | `ctc` (Flash) or `decoder`; `beam` (Performance) or `greedy` (Normal) |
| `MEDX_VOICE_PATHUMMA_MODEL` | `nectec/Pathumma-stt-th-fastconformer-rnnt-large` | Hub id or a local `.nemo` path |
| `MEDX_VOICE_TYPHOON_MODEL`, `MEDX_VOICE_TYPHOON_DEVICE` | `typhoon-ai/typhoon-asr-realtime`, `cpu` | Device `cpu` or `cuda`, for either NeMo model |
| `MEDX_VOICE_CUDA_UUID` | none | Full physical UUID of GPU 0, 1 or 2 for `cuda`. Never GPU 3 |
| `MEDX_VOICE_OPENTHAI_URL`, `MEDX_VOICE_OPENTHAI_LATENCY_MS` | `ws://127.0.0.1:18081/v1/live`, 560 | |
| `MEDX_VOICE_LOCAL_ONLY_ALLOWLIST` | empty (compose: `ws://localhost:7880,http://livekit:7880,ws://127.0.0.1:7880,http://backend:8000,http://visai-asr:8000`) | Comma-separated base URLs of machines we control, read by the worker and the backend. A `local_only` session needs the worker's LiveKit URLs and `MEDX_VOICE_BACKEND_URL` here, the backend's `MEDX_LIVEKIT_URL` and server API URL, and a network ASR (VISAI, OpenThai) too. Empty: every `local_only` session is refused |
| `MEDX_VOICE_VAD_THRESHOLD`, `MEDX_VOICE_ENDPOINT_SILENCE_S`, `MEDX_VOICE_PARTIAL_INTERVAL_S`, `MEDX_VOICE_TURN_SILENCE_S` | 0.015, 0.8, 0.6, 1.5 | Chunked STT and turn taking |
| `MEDX_VOICE_TTS` | `auto` | See above |
| `PAXA_API_KEY` | none | Paxa; synthetic `external_allowed` sessions only |
| `MEDX_VOICE_PAXA_BASE_URL`, `MEDX_VOICE_PAXA_ALLOWED_HOSTS` | `https://api.paxalabs.com`, `api.paxalabs.com` | |
| `MEDX_VOICE_PAXA_TTS_MODEL`, `MEDX_VOICE_PAXA_VOICE`, `MEDX_VOICE_PAXA_STT_MODEL` | `paxa-tts-flash-v2`, `nomyen` (female), `paxa-stt-lite-v1-preview` | |
| `MEDX_LIVEKIT_URL`, `MEDX_LIVEKIT_API_KEY`, `MEDX_LIVEKIT_API_SECRET` | `ws://localhost:7880`, **required**, **required** | The server the worker registers with (the browser's URL; compose's worker uses `ws://127.0.0.1:7880`). No key defaults anywhere |
| `MEDX_LIVEKIT_INTERNAL_URL` (backend only) | compose: `http://livekit:7880` | The backend's URL for LiveKit server API calls; see "LiveKit dev keys" |
| `MEDX_VOICE_EXTRAS` (compose build arg) | empty | `asr` builds the image with Typhoon |

## Docker

- `voice/Dockerfile` copies explicit paths only (`voice/src`, `voice/prompts`, the lock files), never the whole folder. `.dockerignore` excludes every `.env*` file at any depth.
- The base image has no local ASR model. Its default STT is `visai`, a client of the `visai-asr` service, which `docker compose --profile voice up` starts too (it downloads the model on first start, about 3.3 GB). Set `MEDX_VOICE_VISAI_API_KEY` in `.env`. For an in-process model, build with `MEDX_VOICE_EXTRAS=asr` and set `MEDX_VOICE_STT=pathumma` (or `typhoon`).
- The compose `voice` service gets an explicit list of variables (compose fills them from `.env`; one with no value is passed only if set), never `env_file: .env`.

## Review findings, 18 Nov 2026

Codex (gpt-6.2-sol) reviewed the worker. All seven worker findings were real and are fixed as described above: evidence per value (B4), partials and the deadline drain, claim before side effects, egress controls, GPU selection by UUID, Docker/compose, and logs. Judged differently:
- **"Compose fails with a clear message" for missing LiveKit keys** is a start-up check in the `livekit` container, not `${VAR:?}`. Compose evaluates `${VAR:?}` for every service on every command (profiles don't help), so it would break `docker compose up -d --wait postgres s3` in CI and for backend tests.
- **The four backend calls** are five here: `extracting` stays (see "Backend endpoints").
- **Hedge and negation detection** is a word list, so it is conservative: a nearby "ไม่" or "ไม่แน่ใจ" from another clause can make a value `uncertain`. That fails toward asking the nurse, never toward a definite value. *(Superseded 7 Dec 2026: the meaning check decides negation and hedges now; see "Extraction rules".)*

A second Codex (gpt-6.2-sol) pass found seven more; all were real and are fixed as described above:
- **B4 attribution within one turn** (P1): each medicine's dose, unit and frequency are tied to its own span of the quote, and `none` needs a field-wide denial. The span and denial rules are word lists too, so they fail toward `uncertain`: e.g. "ไม่มีค่ะ คุณหมอ ขอบคุณค่ะ" is `none`, but an answer with any non-generic word ("ไม่มีค่ะ แต่เคยผื่นขึ้น") is not. *(Superseded 7 Dec 2026: each dose and frequency is its own claim for the meaning check, and `none` needs the meaning check to affirm a whole-field denial.)*
- **`local_only` through LiveKit and the backend** (P1): the allowlist check above. The backend's internal LiveKit URL (`MEDX_LIVEKIT_INTERNAL_URL`) is set in compose; the backend side is a separate change.
- **A final lost when `listen()` was cancelled** (P2): a final the queue getter already took is kept and returned by `drain()` or the next `listen()`.
- **A lost `extracting` acknowledgement** (P2): re-read before discarding (step 10).
- **GPU** (P3): the physical-index check.
- **Logs** (P3): `invalid_code`.

The room URL the job connects to comes from LiveKit Agents' job info (`RunningJobInfo.url`, a private attribute of `JobContext` in 1.8.11). If a later version moves it, the worker can't see the URL and refuses every `local_only` session rather than guessing.

## Review findings, 20 Nov 2026

A third review found nine more. All were real and are fixed as described above:
- **Browser egress** (P0): the backend checks `MEDX_VOICE_LOCAL_ONLY_ALLOWLIST` before it creates or dispatches a `local_only` session or mints a token for it.
- **Encounter** (P1): the session keeps the patient's encounter; the worker and finalize put it on the intake. `VoiceSessionRequest` in the contract has no `encounter_id`, so the backend takes the patient's current one; no contract change.
- **Room teardown killed extraction** (P1): the room is deleted after finalize, and extraction is bounded by the backend's deadline.
- **Dispatch recovery**: only Twirp `not_found` means "no room"; a ListDispatch timeout is checked with ListRooms; a bare 404 (Twirp's `bad_route` is a 404 too) is an error.
- **Room auto-create**: off in livekit-server; the backend makes the room with CreateRoom before the dispatch.
- **Tokens**: the speaker may publish the microphone only (plus data); observers stay subscribe-only.
- **Audio**: one microphone track; cancelled STT tasks are awaited; a cut-off line clears its queued audio; cleanup is a job shutdown callback.
- **Typhoon prewarm**: one warm process by default and a job limit.
- **Staging** (P1): see [docs/staging.md](../docs/staging.md): the staging env file reaches the backend, the two LiveKit URLs are separate, the worker runs, and the media address is configurable.

## Not verified yet

- One staging-profile run on 23 Nov 2026 (`outputs/medx-livekit-acceptance-20261123/` in the shared workspace) used livekit-server v1.13.11 out of `--dev` with `room.auto_create: false`, Chrome on the same Mac, and live Paxa STT/TTS; extraction and graph models were a local fixture. It verified CreateDispatch on the room the backend made, the token after claim, UDP media, the room staying open for extraction after the browser left, `canPublishSources` refusing a camera, room cleanup and the unclaimed-dispatch timeout. Not checked live yet: a phone or a separate laptop reaching staging through `LIVEKIT_NODE_IP`, and ListDispatch's answer for a room that was never made. The LiveKit glue (`worker.py`) is written against `livekit-agents==1.8.11`, `livekit==1.2.0` and `livekit-api==1.2.3`; the tests drive `LiveKitTransport` with fake rooms and participants and call `request()` with a fake job.
- The backend endpoints in "Backend endpoints" are checked against the real backend by `backend/tests/test_voice_worker_contract.py`.
- The `livekit` start-up check relies on the image having `/bin/sh` (its base is Alpine 3.24, checked from the image's metadata, not by running it).
- Typhoon was not downloaded or run (by instruction). The NeMo call (`ASRModel.from_pretrained(...).transcribe([numpy_audio])`) follows the model card; check the return type on NeMo 2.7.3. `torch.cuda.get_device_properties(0).uuid` is compared without its `GPU-` prefix; check its format on the server's torch.
- The OpenThai reply format. Paxa's real streamed MP3 played in the 23 Nov 2026 run; the tests still use an MP3 made with PyAV.
- Latency against R32's bar (final text within about 500 ms; turn gap under 2 s).

## Open points

- **IntakeFields has no `severity` and no uncertainty marker.** Severity is kept as `"severity: ..."` in `symptoms`, and uncertainty as `"<field>:uncertain"` in `missing_fields`. Adding optional `severity` and `uncertain_fields` would be a minor contract change (1.2.0) for the team to agree. `Utterance` has no field for the ASR original, so it lives in `ClinicalText.text`; an optional `asr_text` would also be a minor change.
- **Paxa model and voice.** `paxa-tts-flash-v2` with `nomyen`, a female Thai voice, because the fixed prompts use the female register (ดิฉัน / ค่ะ). Wan chose v2 with a female voice on 18 Nov 2026. Any female v2 voice works (e.g. `foithong`, `sanaechan`). v1-only voices (`padthai`, `somtam`, …) answer `unknown_voice` on v2. Change with `MEDX_VOICE_PAXA_TTS_MODEL` and `MEDX_VOICE_PAXA_VOICE`.
- **Audio recordings** are not stored (the backend has no service scope for uploads, docs/api open question 1).
- The energy VAD is simple; Silero VAD (`livekit-plugins-silero`) would cut utterances better in noise, at the cost of an ONNX dependency.

### Join readiness and operations

With LiveKit configured, session creation returns an active session with a null token. Fetch the session on
`voice_session_updated` (or poll the individual session) and connect once its token arrives. A token becomes available when LiveKit accepts dispatch and the worker claims the session. An accepted dispatch
that remains unclaimed for 90 seconds fails with `voice_worker_unavailable`, allowing staff to start a new session.
A terminal dispatch failure releases the patient's active slot and queues room cleanup. The staff response uses
`livekit_dispatch_failed`, and the outbox keeps the HTTP status or transport error for operators.

Compose mounts the same read-only Provider registry at `/etc/medx/providers.json` in the backend and worker.
Set `MEDX_GATEWAY_PROVIDERS_FILE` to its host path to override the packaged definitions. Both services receive
the bundled registry's Provider variables, allowlists and request limits. When a custom registry references
additional environment variable names, pass those names to both services in your Compose override.

Worker Gateway calls persist in the `voice-calls` named volume across container replacement. To inspect them, run
`docker compose exec voice cat /home/medx/var/calls.jsonl`. Match start and finish by call ID and look up the
voice session ID on the start record. Graph calls are in Postgres. Include this volume in backups and retention.

Run `docker compose exec backend python -m medx_backend.check_connectivity` to check LiveKit ListRooms with the
configured credentials, each language Provider's model listing, and specialist HTTP reachability. The command
prints status by dependency, sends no patient data or inference requests, and exits nonzero if a dependency is
unconfigured or fails. Specialist HTTP reachability alone does not verify model inference. API liveness and
database/storage readiness continue to use their existing health endpoints.
