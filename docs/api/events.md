# Live events

Reference for `GET /events` (S1-R63). See [connection and replay](README.md#live-events-sse) and the [synthetic visit trace](../clinical-front-door-walkthrough.md).

## How events are written

- Each event is a row in the append-only `events` table, written in the **same transaction** as the change. A change that rolls back never reaches a stream.
- Inserting a row sends `NOTIFY medx_events`; one LISTEN connection per backend process wakes every open stream, and the stream reads new rows from the table. The table is the source of truth, so `Last-Event-ID` can replay anything missed.
- Event ids become visible in id order: a stream that sent id 7 never later finds a new id 6.
- Code: `backend/src/medx_backend/events.py` (one helper per type), `live.py` (the stream), `api/events.py` (the endpoint).

## The message

```text
id: 12
event: checkpoint_decided
data: {"type":"checkpoint_decided","patient_id":"p-demo-001","graph_id":"g-demo-t1","node_id":"nurse_check","item_id":"cr-...","session_id":null,"at":"2026-11-18T03:15:00Z"}
```

`data` is the contract `Event`. `type`, `patient_id` and `at` (server time when written) are always set; the other fields are set or `null` by type, as below. An event carries ids only, never patient data: re-fetch the resource.

## Event types

| Type | When | Fields set | Written by | Re-fetch |
|---|---|---|---|---|
| `item_added` | A patient item is first saved, voice finalize saves its intake, or a checkpoint decision saves its `ConfirmedResult` | `item_id` | Backend item, finalize and decision handlers | Timeline or confirmations |
| `checkpoint_decided` | A reviewer decides a checkpoint. Written right after the `item_added` of the ConfirmedResult, in the same transaction | `graph_id`, `node_id` (the checkpoint node), `item_id` (the ConfirmedResult) | backend now | `GET /checkpoints`, `GET /queue`, the graph |
| `voice_session_updated` | A voice session is created, becomes joinable, or changes status: `extracting`, `completed`, `failed` (also `extracting_timeout`), or `expired` (from the runtime's sweep, or a request that notices first). With LiveKit, "joinable" is one event while the status stays `active`: the dispatch was sent and a worker claimed the session, so the next read carries the join token | `session_id` | backend now | `GET /voice/sessions/{session_id}?include_token=false` |
| `graph_compiled` | The runtime saved a new live graph | `graph_id` | Compile job | `GET /patients/{patient_id}/graphs` or `GET /graphs/{graph_id}` |
| `node_updated` | A node run changed status, for example running, cached, done or failed | `graph_id`, `node_id` | Postgres RunStore | `GET /graphs/{graph_id}` |
| `checkpoint_waiting` | A Human Checkpoint is ready for its reviewer | `graph_id`, `node_id` | Postgres RunStore | `GET /checkpoints` or `GET /queue` |
| `workflow_updated` | Managed encounter work or action history changed. Delivered with `GET /events?workflow=true` | Standard patient-level fields | Managed workflow | Worklist, patient encounters or open encounter workflow |

Notes:
- A live graph typically emits `item_added` → `graph_compiled` → `node_updated` → `checkpoint_waiting`. Independent node updates can interleave. Decisions emit `item_added` for the confirmation, then `checkpoint_decided`. The demo graph `g-demo-t1` is seeded without events.
- For a managed review, the runtime saves the current work item in the `checkpoint_waiting` transaction. Reviews blocked by processing failure use `workflow_updated` so the worklist can expose a retry.
- For model work, fetch the graph and read the node's provider and `node_runs[].gateway_call_ids`. There is no separate model-call event. An abstention is a node output.
- Reading a joinable voice session with the default settings mints a token and writes no event. The staff dashboard follows `voice_session_updated` and reads status with `include_token=false` until a room join needs a token.
- Experiment graphs (Regenerate / Ablation) write **no events**: no `graph_compiled`, `node_updated` or `checkpoint_waiting` for them, and no `item_added` or `checkpoint_decided` for a decision on their checkpoint. They are not live data, and the `Event` type has no field to mark them. Follow an experiment with `GET /graphs/{graph_id}`; the Regenerate and decision responses return its ids.
- The Executor must call these helpers last, just before `commit()`, as `events.py` explains.

## Comments and stream control

| Line | Meaning |
|---|---|
| `: connected`, `retry: 3000`, `id: <n>` | The first message. `id` is where the stream starts; keep it as your last event id. `retry` asks the client to wait 3 s before reconnecting |
| `: heartbeat` | Sent after 15 s with nothing else, so proxies keep the connection open |
| `: login ended` | The last line. The token expired (plus 30 s) or the user was deactivated. Log in again and reconnect with `Last-Event-ID` |
