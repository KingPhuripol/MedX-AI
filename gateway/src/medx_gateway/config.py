"""Gateway settings, read from MEDX_GATEWAY_* environment variables.

Values come from the process environment, then the repo-root `.env` (git-ignored), then a
`.env` in the working directory. Keys are `SecretStr`, so they never show up in a repr or log.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Any

from pydantic import PrivateAttr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

# src/medx_gateway/config.py -> medx/ (the repo root, where the shared .env lives)
REPO_ROOT = Path(__file__).resolve().parents[3]
GATEWAY_ROOT = Path(__file__).resolve().parents[2]
PACKAGE_DIR = Path(__file__).resolve().parent


class GatewaySettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="MEDX_GATEWAY_",
        env_file=(REPO_ROOT / ".env", ".env"),
        extra="ignore",
    )

    providers_file: Path = PACKAGE_DIR / "providers.json"
    """The Provider list (JSON). The default lists the team's vLLM models, an external API and the CXR
    specialist, each read from MEDX_GATEWAY_* variables; an entry whose base_url is empty is skipped.
    See registry.ProviderEntry and the README's 'Providers' section."""

    external_allowlist: Annotated[list[str], NoDecode] = []
    """Comma-separated base URLs an external Provider may use. Empty: no external Provider is allowed."""
    local_only_allowlist: Annotated[list[str], NoDecode] = []
    """Comma-separated base URLs of machines the team controls (the vLLM servers, the specialist). A network
    Provider gets local_only data only when its base URL matches one. Empty: no network Provider gets local_only
    data (fail closed). In-process rules Providers are exempt."""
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

    _env_files: Any = PrivateAttr(default=None)

    def __init__(self, **values: Any) -> None:
        super().__init__(**values)
        # Remember which .env files this instance read (tests pass _env_file=None), so the providers
        # file's ${VAR} references read the same ones.
        self._env_files = values.get("_env_file", self.model_config.get("env_file"))

    @field_validator("external_allowlist", "local_only_allowlist", mode="before")
    @classmethod
    def _split_allowlist(cls, v: object) -> object:
        if isinstance(v, str):
            return [x.strip() for x in v.split(",") if x.strip()]
        return v


def env_values(settings: GatewaySettings) -> dict[str, str]:
    """Variables a providers file may name: the .env files the settings read, then the process
    environment on top (it wins, as for the settings themselves)."""
    from dotenv import dotenv_values

    values: dict[str, str] = {}
    files = settings._env_files or ()
    for f in (files if isinstance(files, tuple | list) else (files,)):
        if f and Path(f).is_file():
            values.update({k: v for k, v in dotenv_values(f).items() if v is not None})
    values.update(os.environ)
    return values
