# Voice Agent worker image. Build from the repo root, because the contract (../) and the Gateway (../gateway)
# are path dependencies:
#   docker build -f voice/Dockerfile .                                  # base worker (STT "visai": the visai-asr service)
#   docker build -f voice/Dockerfile --build-arg VOICE_EXTRAS=asr .     # with Typhoon ASR (NeMo + torch, large)
# No model weights are baked in: Typhoon downloads on first load into the cache volume (see voice/README.md).
FROM ghcr.io/astral-sh/uv:0.11.26 AS uv

FROM python:3.12-slim

COPY --from=uv /uv /uvx /bin/
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1

ARG VOICE_EXTRAS=""

# Same layout as the repo, so the path dependencies resolve.
WORKDIR /app/voice
COPY pyproject.toml README.md /app/
COPY src /app/src
COPY gateway/pyproject.toml /app/gateway/
COPY gateway/src /app/gateway/src

# Dependencies first, so editing worker code doesn't reinstall them.
COPY voice/pyproject.toml voice/uv.lock voice/.python-version /app/voice/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project ${VOICE_EXTRAS:+--extra ${VOICE_EXTRAS}}

# Explicit paths only (never the whole folder), so no stray .env, cache or local file reaches the image.
# .dockerignore also excludes every .env* file at any depth.
COPY voice/README.md /app/voice/README.md
COPY voice/src /app/voice/src
COPY voice/prompts /app/voice/prompts
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev ${VOICE_EXTRAS:+--extra ${VOICE_EXTRAS}}

# The default STT is visai, a client of the visai-asr compose service: no model in this image. With the asr extra,
# MEDX_VOICE_STT=pathumma runs a model in process (CPU by default). The worker checks the configured STT at startup
# and refuses to start if it can't work.
ENV PATH="/app/voice/.venv/bin:$PATH" \
    HF_HOME=/home/medx/.cache/huggingface
RUN useradd --create-home --uid 10001 medx && install -d -o medx -g medx /home/medx/.cache /home/medx/var
USER medx

# `start` is LiveKit Agents' production mode; `dev` adds reload and debug logs.
CMD ["medx-voice", "start"]
