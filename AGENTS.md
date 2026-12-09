# How we work on MedX (for agents and people)

Read this before changing anything. It describes how the team works **now** (last updated 29 Nov 2026, Sem1 week 7). If you change how we work, update this file in the same commit.

## What this repo is

MedX is the KMUTT senior project: the **Case Graph** framework (a typed, per-patient graph of nodes with swappable Providers) and the **AI Clinical Front Door** demo (Voice Agent, care suggestion, Pharma Agent, Clinical Dashboard).

Right now the repo holds:
- the **shared contract** (`src/medx_contracts`, v1.13.0; v1.0.0 was frozen 12 Nov 2026 and every later version only adds to it);
- the **backend** (`backend/`, FastAPI + Postgres + S3 storage): login, patients, data items, file upload and download, graphs, checkpoint decisions, live events (SSE), and the TMT medication catalogue and T3 screening against FEST and the DDInter export (reference data stays local under `data/pharma/`, never committed; get it with `uv run scripts/fetch_pharma_data.py`, which downloads the TMTRF20261116 bundle from the team Drive; see [docs/tmt-reconciliation.md](docs/tmt-reconciliation.md)). It also runs the Case Graph runtime in-process (`backend/src/medx_backend/runtime/`): a saved item writes a compile job in the same transaction, and the runner compiles and executes it with `medx_graph` through the Gateway (Postgres call log, leases, recovery scan). Regenerate makes experiment graphs that stay out of the live queue. Every role and scope rule is in `backend/src/medx_backend/permissions.py`; change rules there, not in the endpoints. Machine callers use service accounts made with `python -m medx_backend.admin`, never staff logins;
- the **Case Graph runtime** (`graph/`, `medx_graph`): the Compiler, Executor and node handlers, with no I/O of its own; the backend supplies the Postgres store and the Gateway port;
- the **evaluation runner** (`evaluation/`, `medx_eval`): runs a JSONL file of cases through the Case Graph and a Single-Prompt baseline with the same Provider, scores both against gold labels (T1 department, Red-flag, T3 Pharma issues, Abstention, cost, Replay) with patient-level bootstrap CIs, and writes `results.json` and a Markdown table labelled "System Evaluation". It talks to models only through the Gateway;
- the **Model Gateway** (`gateway/`): routes model calls to the Providers listed in a JSON file (`gateway/src/medx_gateway/providers.json`; today the team's proof-of-concept vLLM endpoints for Qwen3.5-9B and Gemma-4-12B, one external API and a specialist CXR Provider. The selected backbone Qwen3.8-27B (R19) and our LoRA will be new entries), pins Provider revisions, sends `local_only` data only to allowlisted Providers and logs every call. The Gateway tasks (S1-R70 to R72) are Nui's and Wan's;
- the **Voice Agent worker** (`voice/`, `medx_voice`): a LiveKit Agents worker that runs the intake conversation and saves the result through the backend's internal voice endpoints;
- `docker-compose.yml`, which runs the backend and its dependencies (and LiveKit plus the voice worker under the `voice` profile).

The staff dashboard lives in `frontend/`. The runtime design is in [docs/decisions/case-graph-runtime.md](docs/decisions/case-graph-runtime.md). The [stack decision](docs/decisions/stack.md) records the frontend and training plans.

## Where the truth lives

Read [shared project memory](docs/project-memory/README.md) when picking up work or recovering a previous decision. Update the relevant note when a decision changes, a dataset becomes usable or an experiment produces a result.

| What | Where |
|---|---|
| What we build and why | The proposal v9.6, in `ReportProposal/docs/00`–`21`. That folder is in the shared project folder next to this repo, not in git. Docs 03–07 cover the Case Graph |
| Data and node types, API, model I/O | This repo: `src/medx_contracts/` and the exported `schemas/` |
| Gaps the proposal leaves | [DESIGN.md](DESIGN.md), decisions C1–C12 |
| Libraries and runtime | [docs/decisions/stack.md](docs/decisions/stack.md) |
| Other decisions | `docs/decisions/` (R19 base model, R32 ASR/TTS, Case Graph runtime) |
| How to call the API, and what maps to what | [docs/api/](docs/api/README.md) |
| Tasks, owners, dates | The Notion "Tasks" database (see below), not `MedX_AI_Sched/*.csv` |

If the code and the proposal disagree, ask before picking one. Don't silently follow either.

## Hard rules

1. **MIMIC and hospital data never leave machines we control.** That rules out external model APIs, hosted trackers (W&B cloud, LangSmith), chat assistants and pastebins. The contract marks this data `local_only`, and the Gateway must refuse to send it out. Use synthetic data with external Providers.
2. **Never commit data or secrets.** `.gitignore` blocks `data/`, `datasets/`, DICOM/NIfTI/parquet files, MIMIC folders, `.env` and `*.pem`. Don't work around it.
3. **Red-flag and the Human Checkpoint are mandatory** in every graph, and no model output can clear a red flag. `check_graph()` enforces this; don't weaken it.
4. **The system supports staff; it doesn't decide.** Outputs are suggestions that a nurse, doctor or pharmacist confirms, edits or rejects. Results without expert review are called "System Evaluation".
5. **On the GPU server, GPU 3 is off-limits.** Use only GPUs 0–2, and read `modelharbor-server/AGENTS.md` (in the shared project folder) before running anything there.
6. **R&D work stays with its owners.** Wan and Nano own the model. Nui and Wan own the Case Graph core (Compiler, Executor, Output Store, Replay) and the Gateway; Wan took them over as co-owner on 18 Nov 2026. Don't assign R&D tasks to anyone else.

## The contract

- It was frozen at **v1.0.0** and is now **v1.13.0** after additions:
  - Adding an optional field, type or endpoint is a minor version (1.1.0).
  - Renaming or removing anything, or making a field required, is a major version (2.0.0) and needs the team to agree first.
- Every change does all of these:
  - bumps `version` in `pyproject.toml`;
  - adds a `CHANGELOG.md` entry;
  - re-exports `schemas/`;
  - adds a test in `tests/`.
- Services use the contract types directly. The backend stores them as JSONB, and the frontend generates its TypeScript types from `schemas/openapi.json`. Don't redefine them by hand.

## Commands

```bash
uv sync                                   # Python 3.12, uv only (no pip/conda here)
uv run pytest -q                          # all tests must pass
uvx ruff check src tests scripts          # lint, line length 120
uv run python scripts/export_schemas.py   # regenerate schemas/ after any contract change
```

Backend and dev environment:

```bash
docker compose up --build                    # Postgres, SeaweedFS, backend on http://localhost:8000
cd backend && uv run pytest -q               # backend tests; DB tests skip unless `docker compose up -d --wait postgres s3`
cd backend && uv run alembic revision --autogenerate -m "..."   # new migration, with compose running
cd gateway && uv run pytest -q               # gateway tests, no network
cd graph && uv run pytest -q                 # Case Graph runtime tests, no network
cd evaluation && uv run pytest -q            # evaluation runner tests, no network
cd evaluation && uv run python -m medx_eval run --cases CASES.jsonl --providers PROVIDERS.json --out results/   # Table 3.14 numbers
cd voice && uv run pytest -q                 # voice worker tests, fakes only
cd gateway && uv run python -m medx_gateway.demo   # T1 department suggestion through both live models (needs .env)
```

Every service reads its settings from `MEDX_*` environment variables (`backend/src/medx_backend/config.py`). Copy `.env.example` to `.env` to change them.

CI (`.github/workflows/ci.yml`) runs on every push to `main` and every PR:
- the contract checks above, failing if `schemas/` doesn't match the code;
- backend lint and tests;
- gateway, graph, evaluation and voice lint and tests;
- backend and voice Docker image builds.

## Git

- Remote: `git@github.com:Saltywan/MedX.git` (private). Push over SSH.
- Work goes through a branch per task and a PR:
  - name branches plainly after the work (`allergy-class-match`), with no tool prefix such as `codex/` or `claude/`;
  - CI must be green before merging. `main` has no branch protection or required checks yet, so GitHub auto-merge merges at once: check `gh pr checks` and merge by hand;
  - branch protection and collaborators are Nui's to review under S1-R54.
- Commit subjects are short and imperative. Put task IDs in brackets when there are any, e.g. `MedX shared contract v1.0.0 (R52, R53, R24)`.
- Commits and PRs don't credit AI tools: no `Co-Authored-By` trailer for an agent and no "Generated with" footer.
- Agents commit or push only when a person asks.

## Task tracker (Notion)

The tracker is the "Tasks" database under the [MedX Senior Project](https://app.notion.com/p/4168befbcb22814a96bfefb84279207b) page. It is still a private draft in Wan's workspace until it moves to a teamspace.

**Properties**
- **ID:** e.g. `S1-R24` or `S2-R10`. Always look tasks up by ID.
- **Status:** Not started / Blocked / In progress / In review / Done.
- **Owner:** Wan, Nano, Nui, Faii, Phu, Team or All.
- **Others:** Area, Semester, Schedule, Milestone, Blocker (GPU / Data access / Other task / Team decision), Output (where the result lives) and Notes.

**When work lands**
- Set **Status**, and set **Output** to the repo path or link.
- Add a dated line to **Notes**, e.g. `2026-11-12: …`. Notes is replaced on every update, so keep the old lines.
- If you finished someone else's task, use **In review**, not Done; the owner checks it.
- Don't change **Schedule** dates. Lateness is computed from them.

**Page body:** every task page uses the same layout:
1. A callout, only if the task is late (⚠️), blocked on the GPU (⏸️), waiting on a team decision (❓) or has no dates (📅).
2. A one-line goal.
3. `- [ ]` steps, ticked as work lands.
4. `**Done when:**` …
5. `**Needs:**` with task IDs.

Don't put plans in comments, and don't use labels like "Approach:".

## Reviews

We ask other models (e.g. Codex) to review contract and design changes. They are thorough and often too strict.
- Triage each finding yourself and fix only the real problems.
- Write down what you skipped and why. The README lists the findings we skipped on purpose.

## Writing

- Plain English, short sentences. Say what something does, not how impressive it is.
- Use the proposal's terms exactly: Case Graph, Snapshot, Provider, Reader / Red-flag / Reasoning Node, Human Checkpoint, Abstention, Replay / Regenerate. The glossary is `ReportProposal/docs/19-glossary-and-writing-rules.md`.
- In Thai text, keep technical terms in English (โมเดล, Fine-tune, Provider), following the same doc.
- Dates are absolute (`12 Nov 2026` or `2026-11-12`), never "yesterday" or "next week".
