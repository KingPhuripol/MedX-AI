#!/usr/bin/env bash
# Serve google/medgemma-2-E4B-it (image + text) with vLLM's OpenAI-compatible API, for the Gateway's
# `medgemma-2-e4b` Provider (gateway/README.md, "Providers"). Documentation-grade: run it on the GPU server
# inside the project's vLLM environment, not on a laptop.
#
#   MEDX_GATEWAY_MEDGEMMA_API_KEY=... CUDA_VISIBLE_DEVICES=1 scripts/serve_medgemma.sh [port]
#
# Then, in the Gateway's .env (names only here):
#   MEDX_GATEWAY_MEDGEMMA_BASE_URL=http://<this machine>:<port>/v1
#   MEDX_GATEWAY_MEDGEMMA_MODEL=medgemma-2-e4b            # the --served-model-name below
#   MEDX_GATEWAY_MEDGEMMA_REVISION=<weights revision you pinned, e.g. the HF commit hash>
#   MEDX_GATEWAY_LOCAL_ONLY_ALLOWLIST=...,http://<this machine>:<port>/v1   # only then may local_only data go to it
set -euo pipefail

PORT="${1:-8003}"
HOST="${MEDX_MEDGEMMA_HOST:-127.0.0.1}"   # set to 0.0.0.0 only when the Gateway runs on another machine
GPUS="${CUDA_VISIBLE_DEVICES:-0}"

# GPU 3 is off-limits on the team server (AGENTS.md, hard rule 5). Refuse it anywhere in the list.
case ",${GPUS// /}," in
  *,3,*) echo "refusing to run: CUDA_VISIBLE_DEVICES=${GPUS} includes GPU 3, which is off-limits" >&2; exit 1 ;;
esac
: "${MEDX_GATEWAY_MEDGEMMA_API_KEY:?set MEDX_GATEWAY_MEDGEMMA_API_KEY (the Gateway sends it as the bearer key)}"

export CUDA_VISIBLE_DEVICES="${GPUS}"
export VLLM_API_KEY="${MEDX_GATEWAY_MEDGEMMA_API_KEY}"   # through the environment, so the key is not in `ps`
exec vllm serve google/medgemma-2-E4B-it \
  --served-model-name medgemma-2-e4b \
  --host "${HOST}" \
  --port "${PORT}" \
  --limit-mm-per-prompt '{"image": 1}' \
  --max-model-len 8192 \
  --dtype bfloat16
