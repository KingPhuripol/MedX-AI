# Changelog

## Unreleased

No contract change.

- CI on GitHub Actions: ruff, pytest, and a check that `schemas/` matches the code.
- `schemas/node-library.json` now lists `accepts` / `produces` / `providers` in sorted order, so the export is the same on every run.
- `.gitignore` blocks data and secret files.
- `docs/decisions/stack.md`: library picks for every layer, how the Case Graph runs, and the repo layout.
- `backend/` (medx-backend 0.1.0):
  - FastAPI app with settings, async SQLAlchemy, Alembic and an S3 client;
  - `/health` and `/health/ready`;
  - no tables yet (S1-R58).
- `docker-compose.yml` with Postgres 16, SeaweedFS (S3 storage) and the backend (S1-R55); CI also builds the backend image.
- `AGENTS.md`: how the team works, for agents and people.

## 1.0.0 (12 Nov 2026)

First frozen version.

- **R52:** data items, node outputs, Node Library, Snapshot, Case Graph and `check_graph()`.
- **R53:** OpenAPI spec (`schemas/openapi.json`).
- **R24:** model I/O (`model_io.py`, `schemas/model/`).
- Design decisions C1–C12 (DESIGN.md).
- Three rounds of Codex review; fixes are listed in the README.
