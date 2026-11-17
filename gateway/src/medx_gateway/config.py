"""Gateway settings, read from MEDX_GATEWAY_* environment variables.

Values come from the process environment, then the repo-root `.env` (git-ignored), then a
`.env` in the working directory. Keys are `SecretStr`, so they never show up in a repr or log.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

# src/medx_gateway/config.py -> medx/ (the repo root, where the shared .env lives)
REPO_ROOT = Path(__file__).resolve().parents[3]
GATEWAY_ROOT = Path(__file__).resolve().parents[2]


class GatewaySettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="MEDX_GATEWAY_",
        env_file=(REPO_ROOT / ".env", ".env"),
        extra="ignore",
    )

    # Own model: Qwen on the team's vLLM server.
    qwen_base_url: str | None = None
    qwen_api_key: SecretStr | None = None
    qwen_model: str | None = None

    # Own model: Gemma on the team's vLLM server.
    gemma_base_url: str | None = None
    gemma_api_key: SecretStr | None = None
    gemma_model: str | None = None

    # Optional external API (synthetic / external_allowed data only). Not configured for the PoC.
    external_name: str = "external:api"
    external_base_url: str | None = None
    external_api_key: SecretStr | None = None
    external_model: str | None = None

    # The proxy in front of vLLM rejects requests without a User-Agent it knows.
    user_agent: str | None = None

    # Per-request limits.
    timeout_s: float = 60.0
    max_concurrency: int = 4
    max_tokens: int = 1024

    # Model-call log (R70).
    call_log_path: Path = GATEWAY_ROOT / "var" / "calls.jsonl"
    log_prompts: bool = False
    """Store prompt and response text in the call log. Local debugging only; off by default."""
