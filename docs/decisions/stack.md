# Dev stack and Case Graph runtime

Date: 12 Nov 2026. Status: **picked**. Nui (backend/DevOps owner: R54, R55, R58) and Faii (frontend) should review it. To change a choice, edit this file in a PR and say why.

The proposal (Table 2.1, `ReportProposal/docs/16-tech-stack.md`) fixes the layers: Next.js, FastAPI, PostgreSQL + object storage, Python/Pydantic/asyncio for the Case Graph, vLLM, LiveKit. This page picks the libraries inside those layers and says how the pieces run together.

## 1. The picks

| Part | Pick | Why |
|---|---|---|
| Language / packaging | Python 3.12, **uv**, one repo | Already in use for the contract. One lockfile per package |
| Backend API | **FastAPI** | Proposal choice. Takes the contract's Pydantic models directly; generates `openapi.json` |
| Database | **PostgreSQL 16** | Proposal choice |
| DB access | **SQLAlchemy 2 (async) + asyncpg** | Standard, well documented, works inside the asyncio Executor without blocking |
| Migrations | **Alembic** | Same schema on every machine with one command |
| Stored records | Contract JSON in **JSONB** columns, plus a few indexed columns (patient id, type, `available_at`, status) | The contract stays the single source of truth. Pydantic validates on write and read |
| Files (images, CT, audio) | **SeaweedFS** (S3 API), changed from MinIO on 17 Nov 2026 | One container in Docker, Apache 2.0, actively maintained, mature (since 2015). We self-host because hospital data stays local. The backend only uses the S3 API through boto3, so any S3-compatible server can replace it. The DB keeps only the object key |
| Live updates to the UI | **SSE** (server-sent events) | The browser only listens, so SSE is enough and simpler than WebSocket |
| Auth | Seeded demo users, password login, **PyJWT** token with the role | The demo needs roles, not an identity system. Role is checked per endpoint (`REVIEWER_FOR`) |
| Case Graph | Plain Python + asyncio (see section 2) | Proposal doc 06; LangGraph is not the core |
| Model Gateway | Python package called in-process; **OpenAI Python SDK** pointed at vLLM or an external API | vLLM is OpenAI-compatible, so one client covers both. Guided decoding via `response_format` |
| Model serving | **vLLM** (OpenAI-compatible) | Proposal choice. Runs outside docker-compose, reached by URL |
| Voice | **LiveKit Agents** (Python) + local `livekit-server` | Proposal choice. STT/TTS per `R32-asr-tts.md` |
| Frontend | **Next.js** (App Router) + TypeScript | Proposal choice |
| Frontend UI | **Tailwind CSS + shadcn/ui** | Fast to build, components live in our code, easy to match Figma tokens |
| Frontend data | **TanStack Query**, types from **openapi-typescript**, **MSW** mocks until the backend is ready | Types always match `schemas/openapi.json` |
| Voice UI | **LiveKit React components** | Ready-made room, mic and transcript parts |
| Dev environment | **docker compose**: postgres, s3 (SeaweedFS), livekit-server, backend, frontend | One command on any laptop. vLLM / GPU stays outside |
| Tests and lint | pytest + ruff (Python), ESLint (frontend), GitHub Actions CI | CI already runs for the contract |
| Logs | Structured JSON logs to stdout; model-call log as a Postgres table (R70) | Nothing with patient text leaves our machines |
| Training tracking | **MLflow**, self-hosted | Hosted trackers would receive MIMIC-derived text |

## 2. How the Case Graph runs

- **Compiler and Executor are one Python package**, `medx_graph`, next to `medx_contracts`. It doesn't import FastAPI, so it is tested on its own with a fake provider.
- **The Executor runs inside the backend process** as asyncio tasks. No Celery, Redis or separate worker in Sem1.
- **All run state is in Postgres**: graph runs, node status (pending / running / done / abstained / failed / skipped), outputs. A run waiting for staff confirmation is just a status row, as proposal doc 06 says. On restart, the backend reloads runs that were mid-way and reruns their unfinished nodes (finished outputs are reused through `CacheKey`).
- **Per node:** `rule_abstention` → Gateway call → `to_outputs` + `check_output` → store → push an SSE event.
- **Limits:** one `asyncio.Semaphore` per provider (the GPU and paid APIs can't take unlimited parallel calls), and a timeout plus one retry per node.

```text
Dashboard / Voice Agent
        │ HTTP (FastAPI)               SSE events ▲
        ▼                                         │
   Backend API ── Postgres (items, outputs, runs, confirmations, model-call log)
        │     └── SeaweedFS, S3 API (images, audio)
        │ new data item
        ▼
  medx_graph: Compiler → Executor (asyncio, same process)
        │ per node
        ▼
  Gateway ── vLLM (own model) / external API (synthetic only) / rules
```

**When to move the Executor to its own worker:** if graph runs make the API slow, or runs must survive deploys without the reload step. The move is small because `medx_graph` doesn't depend on the web layer; a Postgres-backed queue would be the first thing to try.

## 3. Repo layout

```text
MedX/
  src/medx_contracts/   shared contract (exists)
  graph/                medx_graph: Compiler + Executor
  gateway/              Model Gateway: provider adapters, data-policy guard, call log
  backend/              FastAPI app, SQLAlchemy models, Alembic migrations
  frontend/             Next.js app
  voice/                LiveKit Agents worker
  training/             fine-tuning and evaluation scripts
  docker-compose.yml
```

Each Python folder is its own uv package that depends on `medx_contracts`. Moving the contract into a `contracts/` folder is fine later; it isn't worth breaking imports now.

## 4. Not picked

- **LangGraph** as the Executor: allows cycles, its replay can't drop a node or swap a provider, and it invites "so the contribution is LangGraph?" (proposal doc 06).
- **Celery / Redis / RQ:** an extra service with nothing to do until load needs it.
- **SQLModel:** less code for simple tables, but our records are JSONB holding contract types, which it doesn't help with.
- **MinIO:** the original pick. Upstream stopped publishing images in Oct 2025 and archived the project in 2026, so security fixes stop. Garage (AGPL, narrower S3 support) was the runner-up; RustFS was too new.
- **WebSocket:** the dashboard only receives, so SSE is enough.
- **A hosted auth provider (Auth0, Clerk, Supabase):** sends user data out and is more than a demo needs.
- **Hosted tracing / tracking (W&B cloud, LangSmith):** would receive MIMIC-derived text.
