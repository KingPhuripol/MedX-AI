# Backend image. Build from the repo root, because the contract, graph/ and gateway/ are dependencies:
#   docker build -f backend/Dockerfile .
FROM ghcr.io/astral-sh/uv:0.11.26 AS uv

FROM python:3.12-slim

COPY --from=uv /uv /uvx /bin/
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1

# Same layout as the repo, so the path dependencies resolve: the contract (`..`), the Case Graph
# runtime (`../graph`) and the Model Gateway (`../gateway`).
WORKDIR /app/backend
COPY pyproject.toml README.md /app/
COPY src /app/src
COPY graph/pyproject.toml /app/graph/
COPY graph/src /app/graph/src
COPY gateway/pyproject.toml /app/gateway/
COPY gateway/src /app/gateway/src
# The Voice Agent worker (`../voice`) is only a dev dependency (tests/test_voice_worker_contract.py) and is
# not installed here, but `uv sync --locked` still reads its metadata, so its pyproject.toml must be present.
COPY voice/pyproject.toml /app/voice/

# Dependencies first, so editing backend code doesn't reinstall them.
COPY backend/pyproject.toml backend/uv.lock /app/backend/
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --no-install-project

COPY backend /app/backend
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev

ENV PATH="/app/backend/.venv/bin:$PATH"
RUN useradd --create-home --uid 10001 medx
USER medx

EXPOSE 8000
# Apply migrations, then serve. docker-compose.yml overrides this to add --reload for development.
CMD ["sh", "-c", "alembic upgrade head && exec uvicorn medx_backend.main:app --host 0.0.0.0 --port 8000"]
