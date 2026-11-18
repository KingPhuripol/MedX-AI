"""Gateway settings, read from MEDX_GATEWAY_* environment variables.

Values come from the process environment, then the repo-root `.env` (git-ignored), then a
`.env` in the working directory. Keys are `SecretStr`, so they never show up in a repr or log.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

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
    qwen_revision: str | None = None
    """Weights / version string the team sets. Required when the Provider is configured."""

    # Own model: Gemma on the team's vLLM server.
    gemma_base_url: str | None = None
    gemma_api_key: SecretStr | None = None
    gemma_model: str | None = None
    gemma_revision: str | None = None

    # Optional external API (synthetic / external_allowed data only).
    external_name: str = "external:api"
    external_base_url: str | None = None
    external_api_key: SecretStr | None = None
    external_model: str | None = None
    external_revision: str | None = None
    external_allowlist: Annotated[list[str], NoDecode] = []
    """Comma-separated base URLs an external Provider may use. Empty: no external Provider is allowed."""
    local_only_allowlist: Annotated[list[str], NoDecode] = []
    """Comma-separated base URLs of machines the team controls (the vLLM servers, the specialist). A network
    Provider gets local_only data only when its base URL matches one. Empty: no network Provider gets local_only
    data (fail closed). In-process rules Providers are exempt."""
    external_image_input: bool = False
    """The external API takes images: it may serve Reader: CXR (synthetic images only)."""

    # Optional specialist model (team-hosted HTTP JSON service that returns Findings for CXR images).
    specialist_name: str = "specialist:cxr"
    specialist_url: str | None = None
    specialist_api_key: SecretStr | None = None
    specialist_model: str | None = None
    specialist_revision: str | None = None

    # The proxy in front of vLLM rejects requests without a User-Agent it knows.
    user_agent: str | None = None

    # Per-request limits.
    timeout_s: float = 60.0
    max_concurrency: int = 4
    max_tokens: int = 1024
    max_image_bytes: int = 10 * 1024 * 1024
    """Largest image file the Gateway attaches (CXR PNG/JPEG)."""

    require_pinned_revision: bool = False
    """Refuse a ProviderRef without model_version. The Compiler should always pin."""

    # Model-call log (R70): JSONL for local development; the backend injects its Postgres sink.
    call_log_path: Path = GATEWAY_ROOT / "var" / "calls.jsonl"

    @field_validator("external_allowlist", "local_only_allowlist", mode="before")
    @classmethod
    def _split_allowlist(cls, v: object) -> object:
        if isinstance(v, str):
            return [x.strip() for x in v.split(",") if x.strip()]
        return v
