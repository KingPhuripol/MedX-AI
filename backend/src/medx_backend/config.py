"""Settings, read from environment variables prefixed with MEDX_ (see .env.example at the repo root)."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="MEDX_", env_file=".env", extra="ignore")

    # The defaults match docker-compose.yml, so `uv run uvicorn` on a laptop works against the compose services.
    database_url: str = "postgresql+asyncpg://medx:medx@localhost:5432/medx"

    s3_endpoint_url: str = "http://localhost:8333"
    s3_access_key: str = "medx"
    s3_secret_key: str = "medx-dev-secret"
    s3_bucket: str = "medx-files"
    s3_region: str = "us-east-1"

    # Seconds to wait for Postgres / object storage before a health check reports them down.
    dependency_timeout: float = 3.0

    cors_origins: list[str] = ["http://localhost:3000"]


@lru_cache
def get_settings() -> Settings:
    return Settings()
