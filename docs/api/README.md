# MedX backend API guide

For people who build the Clinical Dashboard and the Voice Agent. It describes the backend as it is on 18 Nov 2026: contract **v1.1.0**, `medx-backend` 0.1.0.

- The contract is the source of truth for types: `src/medx_contracts/api.py` and the exported [`schemas/openapi.json`](../../schemas/openapi.json). Generate frontend types from it; don't copy them from here.
- Who may call what is in one file: `backend/src/medx_backend/permissions.py`.
- [mapping.md](mapping.md) maps each endpoint to its code, permission, tasks and tests. [events.md](events.md) lists the live event types.

## Contents

1. [Run it](#run-it)
2. [Auth](#auth)
3. [Conventions](#conventions): errors, request ids, retries, server-owned fields
4. [Endpoints](#endpoints): auth, patients and items, files, graphs and Snapshots, checkpoints, queue, live events, voice sessions, health
5. [Internal endpoints](#internal-endpoints) (not in the contract)
6. [Not built yet](#not-built-yet)
7. [Open questions](#open-questions)

## Run it

```bash
docker compose up --build        # Postgres 16, SeaweedFS (S3) and the backend
curl -s localhost:8000/health    # {"status":"ok","version":"0.1.0","contract_version":"1.1.0"}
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

`GET /me` returns the logged-in `User`. A service token gets 403 `staff_only`.

```bash
curl -s $B/me -H "$A"     # {"user_id":"nurse-demo","display_name":"Demo Nurse","role":"nurse"}
```

### Service accounts

Machine callers use service tokens, never staff logins. They are made with the admin CLI; there is no HTTP endpoint for accounts.

```bash
docker compose exec backend python -m medx_backend.admin create-service --name voice-1 --kind voice_agent
docker compose exec backend python -m medx_backend.admin list
# also: deactivate-service, create-user, set-password, deactivate-user
```

- `create-service` prints the token once, on stdout. Only its sha256 is stored. Keep it in the service's own env file, never in git or chat.
- `--scope` narrows the scopes; by default the account gets every scope its kind may have:

| Kind | Scopes it may have | What they allow |
|---|---|---|
| `voice_agent` | `items:voice` | post `voice_agent` ClinicalText items |
| | `voice_sessions:write` | `POST /internal/voice/sessions/{session_id}/status` |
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
| 404 | `not_found` | The patient, graph, checkpoint, file or voice session doesn't exist |
| 409 | `id_conflict` | An `item_id` is already used by a different item, or an edited output reuses an existing `output_id` |
| 409 | `already_decided` | Someone already decided this checkpoint; the first decision wins |
| 409 | `not_waiting` | The checkpoint's node is not waiting for a decision |
| 409 | `active_session_exists` | The patient already has an active voice session; `detail` names it |
| 409 | `bad_transition` | The voice worker asked for a status change the lifecycle doesn't allow (internal) |
| 413 | `too_large` | Upload is bigger than `MEDX_MAX_UPLOAD_MB` (default 512) |
| 415 | `unsupported_type` | Upload content type is not allowed |
| 422 | `validation_error` | The body, query or header doesn't match the contract (wrong type, unknown field, naive timestamp, voice `language` over 32 characters...) |
| 422 | `wrong_patient` | The item's `patient_id` differs from the one in the path |
| 422 | `bad_source` | An item with source `human_checkpoint`; those only come from a checkpoint decision |
| 422 | `unknown_file` | The item's `FileRef` wasn't uploaded for this patient with this sha256 |
| 422 | `reviews_mismatch` | A decision doesn't review every output shown exactly once |
| 422 | `bad_edit` | An edit changes the output type, graph or node, or two edits share an `output_id` |
| 422 | `bad_result_item` | The voice worker's `result_item_id` isn't a ClinicalText of the same patient (internal) |
| 429 | `too_many_attempts` | Too many failed logins; wait `Retry-After` seconds |
| 500 | `internal_error` | A bug. `detail` is only "internal server error"; report the `X-Request-ID` |
| 501 | `not_implemented` | Regenerate, until the Compiler exists |
| 502 | `storage_error` | The file is recorded but object storage didn't return it |
| 404, 405 | `null` | Unknown path or wrong method (framework errors have no code) |

### Request ids

Every response has an `X-Request-ID` header. Send your own (1–64 characters of `A–Z a–z 0–9 . _ -`) and it is kept; otherwise the backend makes one. When something goes wrong, report this id: the access log has one line per request with it.

### Retries and idempotency

| What | Same request again | Different request, same id |
|---|---|---|
| `POST /patients/{patient_id}/items` | 201 with the same `ItemCreated`; nothing new is stored, no new event, no compile trigger | 409 `id_conflict` |
| `POST /patients/{patient_id}/files` | 201 with the same `FileRef` (same bytes for the same patient) | n/a: the id is the sha256 |
| `POST /checkpoints/{checkpoint_id}/decision` | 409 `already_decided`: the first decision wins, even if it was yours | 409 `already_decided` |
| `POST /voice/sessions` | 409 `active_session_exists` while the first is active; use the session named in `detail` | n/a |
| `POST /internal/voice/sessions/{session_id}/status` | 200 with the session; nothing new is recorded (usage numbers in the repeat are ignored) | 409 `bad_transition` |
| `POST /patients` | creates another patient: the server makes the id, so don't retry blindly | n/a |

"The same item" means the same field values as you sent them, `available_at` included, even though the server replaces `available_at` for live entries. Keep the body you sent and resend exactly that. The same instant in another timezone offset counts as the same.

### Server-owned fields (DESIGN.md C5)

The client sends these, because the types require them, but the server decides them:
- `available_at` of live items (`staff_entry` and `voice_agent` sources) becomes the receipt time. Imported items keep their own.
- `ordered_by` of a doctor's new-order MedicationList becomes the doctor's user id.
- The author of an item is the caller (stored with the item, not in its JSON).
- In a checkpoint decision: the ConfirmedResult's `item_id`, actor, role, times and `data_policy` (most restrictive of every output reviewed, rejections included). An edited output gets `produced_at` = now and the original's `data_policy`.
- Patient ids (`p-...`) and voice session ids (`vs-...`).

Client-made ids are `item_id` and the `output_id` of an edit. Records are never updated or deleted (C12): a correction is a new item.

### Times

Every timestamp is ISO 8601 with a timezone; a timestamp without one gets 422. The backend answers in UTC.

## Endpoints

"Who" names the `Action` in `permissions.py` and the roles that have it. Every endpoint can also answer 401, 403 and 422 as above. Contract types are in `src/medx_contracts/` (most in `api.py`).

### Auth

| Method and path | Who | Body → response | Codes |
|---|---|---|---|
| `POST /auth/login` | anyone | `LoginRequest` → `TokenResponse` | 200, 401, 422, 429 |
| `GET /me` | any staff | → `User` | 200, 401, 403 |

### Patients and items

| Method and path | Who | Body → response | Codes |
|---|---|---|---|
| `POST /patients` | `create_patient`: nurse, doctor, admin | `PatientCreate` → `Patient` | 201 |
| `GET /patients/{patient_id}` | `read_patient`: all staff | → `Patient` | 200, 404 |
| `GET /patients/{patient_id}/timeline?until=` | `read_patient` | → `list[PatientDataItem]` | 200, 404 |
| `POST /patients/{patient_id}/items` | depends on the item's source (below) | `NewDataItem` → `ItemCreated` | 201, 404, 409, 422 |

- `POST /patients` always marks the patient `synthetic: true` (no real patients until a hospital data agreement exists). It writes a patient.
- The timeline is every item, `ConfirmedResult` included, ordered by `available_at`. `until` keeps items with `available_at` ≤ `until`.
- Who may post an item depends on `source.kind`:

| Source | Who | Notes |
|---|---|---|
| `staff_entry` | `add_item:staff_entry`: all staff | A `MedicationList` with `list_kind: new_order` also needs `enter_new_order`: doctor only |
| `voice_agent` | `add_item:voice_agent`: a service with scope `items:voice` | `ClinicalText` only |
| `human_checkpoint` | nobody | 422 `bad_source`; ConfirmedResults come only from a decision |
| `mimic_*`, `ct_rate`, `brats`, `hospital`, `synthetic` | `add_item:import`: admin | Keep their own `available_at` |

- Checks run in this order: path and body patient match (422 `wrong_patient`), permission (403), patient exists (404), repost (201 or 409), file reference (422 `unknown_file`).
- A new item writes an `item_added` event and then calls the compile trigger. `graph_id` in the response is always `null` until the Compiler exists (S1-R65).
- The contract checks the item itself: `data_policy` must be explicit for staff entries, MIMIC and hospital items are always `local_only`, and so on (see the root README, "Rules the types enforce").

```bash
curl -s "$B/patients/p-demo-001/timeline?until=2026-11-12T10:00:00%2B07:00" -H "$A" | jq '.[].item_id'

# Writes a new item (append-only; it can't be removed). Pick a new item_id each time.
curl -s $B/patients/p-demo-001/items -H "$A" -H 'content-type: application/json' -d '{
  "item_id": "it-vitals-example-1", "patient_id": "p-demo-001", "data_type": "Vitals",
  "available_at": "2026-11-18T09:00:00+07:00", "source": {"kind": "staff_entry"},
  "data_policy": "external_allowed", "heart_rate": 88, "spo2": 97}'
# 201 {"item_id":"it-vitals-example-1","graph_id":null}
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
| `POST /graphs/{graph_id}/regenerate` | `regenerate`: all staff | `RegenerateRequest` → `GraphSummary` | **501** `not_implemented`, 404 |

- `GraphDetail` has the `CaseGraph`, its status, every `NodeRun` (in graph node order) and the node outputs. Staff edits are not in it; they are in the checkpoint's ConfirmedResult.
- The Snapshot is exactly what the graph was built from, for Replay and audit.
- Graphs are only created by the demo seed for now. The Compiler (S1-R65) and Executor (S1-R66) will add them.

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
- A checkpoint id is `{graph_id}:{node_id}`, e.g. `g-demo-t1:nurse_check`.
- A checkpoint's `outputs` are every output that reaches it along an edge, Red-flag `Alerts` included. `alerts` repeats the alerts on their own.
- **Decision rules (C1):** exactly one review per output shown (422 `reviews_mismatch`). `confirm` and `reject` have no `edited_output`. `edit` sends a copy with a new `output_id`, the same `output_type` and the same `graph_id` and `node_id` (422 `bad_edit`; 409 `id_conflict` if the id exists). Admins can't decide (403 `forbidden`); the wrong clinical role gets 403 `wrong_reviewer`.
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
- A patient is in a role's queue when a checkpoint for that role is waiting. With nothing waiting, the patient is one stage after the last decided checkpoint (T1 if none). `admin` sees every patient at their earliest waiting stage.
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

**Lifecycle.** Staff create a session; the Voice Agent worker moves it on with the internal status endpoint:

```text
POST /voice/sessions
        │
        ▼
     active ──worker "extracting"──► extracting ──worker "completed" + result_item_id──► completed
        │                                │
        ├──worker "failed" + error───────┴──worker "failed" + error──────────────────► failed
        │
        └──expires_at passed (noticed on the next request that reads it)─────────────► expired
```

- At most one `active` session per patient. Creating a second gets 409 `active_session_exists`; `detail` names the active one. After a reload, find it with `GET /voice/sessions?patient_id=...`.
- **Token only while active.** Each read of an active session (create, list or get) returns a fresh LiveKit join token for the caller, valid until `expires_at`. Each mint writes a usage row. Tokens are never stored. Other statuses have `token: null`.
- A session lasts `MEDX_VOICE_SESSION_TTL_MINUTES`, default 15. There is no background job: an active session past `expires_at` becomes `expired` when a request next reads or touches it. `extracting` never expires.
- Without the `MEDX_LIVEKIT_*` settings (dev only), `server_url` is `ws://localhost:7880` and the token is an obviously fake `dev-fake-token...` string.
- A `completed` session points to the saved ClinicalText (`result_item_id`); a `failed` one has `error`.
- Every status change writes a `voice_session_updated` event, an audit entry and a usage row.
- The backend can't end a LiveKit call. The worker must close the room at `expires_at` (S1-R33).

```bash
# Writes a session (it stays in the database and expires after 15 minutes).
curl -s $B/voice/sessions -H "$A" -H 'content-type: application/json' \
  -d '{"patient_id":"p-demo-001","mode":"cascade","language":"th"}'
# 201 {"session_id":"vs-...","status":"active","server_url":"ws://localhost:7880","token":"dev-fake-token...", ...}
# Again within 15 minutes:
# 409 {"detail":"patient 'p-demo-001' already has an active voice session 'vs-...'","code":"active_session_exists"}
curl -s "$B/voice/sessions?patient_id=p-demo-001" -H "$A" | jq '.[] | {session_id, status}'
```

**For the Voice Agent worker** (service `voice_agent`, both scopes):
1. Post the intake as a `ClinicalText` item with `source.kind` `voice_agent` (scope `items:voice`).
2. Move the session to `completed` with that item's id as `result_item_id` (scope `voice_sessions:write`, see [below](#post-internalvoicesessionssession_idstatus)).

### Health

| Method and path | Who | Response |
|---|---|---|
| `GET /health` | anyone | `{"status":"ok","version":...,"contract_version":...}`; doesn't touch Postgres or storage |
| `GET /health/ready` | anyone | `{"status":"ok"|"degraded","checks":{"database":...,"storage":...}}`; 503 when either is down |

Health is not in the contract.

## Internal endpoints

These are **not part of the contract** and are left out of the OpenAPI document. They may change without a contract version. Don't build the dashboard on them.

### `POST /internal/voice/sessions/{session_id}/status`

Called by the Voice Agent worker (S1-R33), with a service token that has `voice_sessions:write`. Staff tokens get 403 `service_only`.

Body (`StatusChange` in `api/voice.py`; unknown fields are 422):

| Field | Type | Rule |
|---|---|---|
| `status` | `extracting`, `completed` or `failed` | the target status |
| `result_item_id` | string | required for `completed`, and only then; a ClinicalText of the same patient (422 `bad_result_item`) |
| `error` | string, 1–2000 characters | required for `failed`, and only then |
| `usage` | object, optional | `audio_seconds`, `asr_seconds`, `llm_tokens_in`, `llm_tokens_out`, `tts_characters`, `asr_model`, `llm_model`, `tts_model` |

- Returns the `VoiceSession` (200), without a token.
- Allowed: `active` → `extracting` → `completed`; `active` or `extracting` → `failed`. Anything else is 409 `bad_transition`, including any change to an expired session.
- Sending the same change again (same status, `result_item_id` and `error`) returns 200 and records nothing. The same status with other details is 409 `bad_transition`.

```bash
# Writes a status change. VOICE_TOKEN is the mxs_ token from create-service.
curl -s $B/internal/voice/sessions/vs-0123456789ab/status -H "Authorization: Bearer $VOICE_TOKEN" \
  -H 'content-type: application/json' -d '{"status":"extracting","usage":{"audio_seconds":95.5}}'
```

### `GET /internal/voice/usage`

Admins only (`read_voice_usage`). Query: `since` (inclusive), `until` (exclusive), `patient_id`, `limit` (1–10000, default 1000). Returns `{rows, totals}`: rows newest first, totals over every matching row (`rows`, `sessions`, `events` per kind `minted`/`extracting`/`completed`/`failed`/`expired`, and the summed numbers). For S2-R46.

### `GET /internal/audit`

Admins only (`read_audit`). Query: `patient_id`, `actor` (a user or service id), `action` (e.g. `item_added`, `checkpoint_decided`, `login_failed`), `since` (inclusive), `until` (exclusive), `before`, `limit` (1–500, default 100). Returns `{entries, next_before}`, newest first. For the next page pass `next_before` as `before`, until it is `null`. Reads are not audited. For S2-R45.

```bash
ADMIN=$(curl -s $B/auth/login -H 'content-type: application/json' \
  -d '{"username":"admin-demo","password":"medx-demo"}' | jq -r .access_token)
curl -s "$B/internal/audit?patient_id=p-demo-001&limit=5" -H "Authorization: Bearer $ADMIN"
```

## Not built yet

| What | State | Task (owner) |
|---|---|---|
| Regenerate | `POST /graphs/{graph_id}/regenerate` checks the graph exists, then answers 501 `not_implemented` | S1-R68 (Nui), needs S1-R65 |
| Compile on new data | `POST .../items` calls `app.state.compile_trigger` after commit; the default does nothing, so `graph_id` stays `null`. Hook: `backend/src/medx_backend/compile_trigger.py` | S1-R65 (Nui) |
| Running graphs | No node runs or outputs are written except by the seed. The Executor will write `graph_compiled`, `node_updated` and `checkpoint_waiting` events with `events.py` | S1-R66, S1-R67 (Nui) |
| Replay | No endpoint. `GET /graphs/{graph_id}/snapshot` already returns what a Replay needs as input | S1-R68 (Nui), S2-R45 |
| Voice Agent worker | The backend side exists; the worker (LiveKit Agents) does not | S1-R33 (Wan, Nano) |
| Pagination | List endpoints return everything; see [mapping.md](mapping.md#lists-that-will-need-pagination) | contract change, later |

## Open questions

Places where the code and the contract disagree, or where a choice is still open. (Contract 1.1.0 now lists the login 401/429, download 502, Regenerate 501 and the three decision 409 codes, and no longer says `data_policy` is checked per role.)

1. **The Voice Agent service can't upload audio.** `audio/webm` is allowed for Voice Agent recordings (`storage.py`), but `POST /patients/{patient_id}/files` is staff only, and no service scope allows uploads. A browser can upload a recording with the staff token; if the worker should store recordings itself, it needs a scope.
2. **Reads of an active voice session write.** `GET /voice/sessions` and `GET /voice/sessions/{session_id}` mint a token and write a usage row each time. A GET with a side effect is by design (S2-R46), but polling them inflates `minted` counts. The contract doesn't mention it.
