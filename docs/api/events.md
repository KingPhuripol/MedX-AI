# Live events

Reference for `GET /events` (S1-R63), as of 18 Nov 2026. How to connect, resume and authenticate is in [README.md](README.md#live-events-sse).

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
| `item_added` | A new item is saved by `POST /patients/{patient_id}/items` (not a repost), or a checkpoint decision saves its `ConfirmedResult` | `item_id` | backend now | timeline; confirmations if it is a ConfirmedResult |
| `checkpoint_decided` | A reviewer decides a checkpoint. Written right after the `item_added` of the ConfirmedResult, in the same transaction | `graph_id`, `node_id` (the checkpoint node), `item_id` (the ConfirmedResult) | backend now | `GET /checkpoints`, `GET /queue`, the graph |
| `voice_session_updated` | A voice session is created or changes status: `extracting`, `completed`, `failed` (also `extracting_timeout`), or `expired` (from the runtime's sweep, or a request that notices first) | `session_id` | backend now | `GET /voice/sessions/{session_id}` |
| `graph_compiled` | The Compiler saved a new graph version | `graph_id` | Compiler later (S1-R65), with `events.graph_compiled` | `GET /patients/{patient_id}/graphs`, the graph |
| `node_updated` | A node run changed status (running, done, abstained, failed...) | `graph_id`, `node_id` | Executor later (S1-R66), with `events.node_updated` | `GET /graphs/{graph_id}` |
| `checkpoint_waiting` | A Human Checkpoint is ready for its reviewer | `graph_id`, `node_id` | Executor later (S1-R66), with `events.checkpoint_waiting` | `GET /checkpoints`, `GET /queue` |

Notes:
- Until the Compiler and Executor exist, only `item_added`, `checkpoint_decided` and `voice_session_updated` occur. The demo graph `g-demo-t1` is seeded without events.
- Reading an active voice session mints a token but writes no event; only status changes do.
- Experiment graphs (Regenerate / Ablation) write **no events**: no `graph_compiled`, `node_updated` or `checkpoint_waiting` for them, and no `item_added` or `checkpoint_decided` for a decision on their checkpoint. They are not live data, and the `Event` type has no field to mark them. Follow an experiment with `GET /graphs/{graph_id}`; the Regenerate and decision responses return its ids.
- The Executor must call these helpers last, just before `commit()`, as `events.py` explains.

## Comments and stream control

| Line | Meaning |
|---|---|
| `: connected`, `retry: 3000`, `id: <n>` | The first message. `id` is where the stream starts; keep it as your last event id. `retry` asks the client to wait 3 s before reconnecting |
| `: heartbeat` | Sent after 15 s with nothing else, so proxies keep the connection open |
| `: login ended` | The last line. The token expired (plus 30 s) or the user was deactivated. Log in again and reconnect with `Last-Event-ID` |
