"""Settings, read from environment variables prefixed with MEDX_ (see .env.example at the repo root)."""

from functools import lru_cache
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEV_JWT_SECRET = "dev-only-insecure-jwt-secret-do-not-use-outside-dev"
DEV_S3_SECRET = "medx-dev-secret"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="MEDX_", env_file=".env", extra="ignore")

    # "dev" allows the built-in secrets and the demo seed. Anything else (e.g. "staging") requires real secrets.
    environment: str = "dev"

    # Logs go to stdout: JSON lines, or plain text. The default is text in dev and JSON elsewhere.
    log_level: str = "INFO"
    log_format: Literal["json", "text"] | None = None

    # /docs, /redoc and /openapi.json. The default is on in dev and off elsewhere.
    docs_enabled: bool | None = None

    # The defaults match docker-compose.yml, so `uv run uvicorn` on a laptop works against the compose services.
    database_url: str = "postgresql+asyncpg://medx:medx@localhost:5432/medx"
    # Connection pool per process. An open /events stream does not hold a pooled connection.
    db_pool_size: int = Field(default=10, ge=1)
    db_max_overflow: int = Field(default=10, ge=0)
    db_pool_timeout: float = Field(default=10.0, gt=0, description="Seconds to wait for a free connection.")
    # Postgres statement_timeout for the app's sessions; 0 turns it off. Migrations and the LISTEN
    # connection for /events use their own connections and are not affected.
    db_statement_timeout_ms: int = Field(default=15_000, ge=0)

    s3_endpoint_url: str = "http://localhost:8333"
    s3_access_key: str = "medx"
    s3_secret_key: str = DEV_S3_SECRET
    s3_bucket: str = "medx-files"
    s3_region: str = "us-east-1"
    max_upload_mb: int = 512
    s3_connect_timeout: float = Field(default=3.0, gt=0)
    s3_read_timeout: float = Field(default=30.0, gt=0, description="Seconds to wait on one socket read.")
    s3_max_attempts: int = Field(default=3, ge=1, description="Tries per S3 call, the first one included.")

    jwt_secret: str = DEV_JWT_SECRET
    jwt_ttl_minutes: int = 12 * 60

    # Password for the seeded demo users (nurse-demo, doctor-demo, pharmacist-demo, admin-demo). Dev only.
    demo_password: str = "medx-demo"

    # Seconds to wait for Postgres / object storage before a health check reports them down.
    dependency_timeout: float = 3.0

    cors_origins: list[str] = ["http://localhost:3000"]

    # Failed logins allowed per username and client IP within the window before /auth/login answers 429.
    # Counted in memory, per process.
    login_max_failures: int = Field(default=5, ge=1)
    login_failure_window_seconds: int = Field(default=300, ge=1)

    # Voice sessions (DESIGN.md C7). With all three LiveKit settings the backend mints real LiveKit join
    # tokens; without them it hands out fake dev tokens, which is refused outside dev.
    livekit_url: str | None = None
    livekit_api_key: str | None = None
    livekit_api_secret: str | None = None
    voice_session_ttl_minutes: int = Field(default=15, gt=0)

    @property
    def dev(self) -> bool:
        return self.environment == "dev"

    @model_validator(mode="after")
    def _no_dev_secrets_outside_dev(self) -> "Settings":
        if self.log_format is None:
            self.log_format = "text" if self.dev else "json"
        if self.docs_enabled is None:
            self.docs_enabled = self.dev
        if not self.dev and self.jwt_secret == DEV_JWT_SECRET:
            raise ValueError("MEDX_JWT_SECRET must be set when MEDX_ENVIRONMENT is not 'dev'")
        if not self.dev and "*" in self.cors_origins:
            raise ValueError("MEDX_CORS_ORIGINS can't contain '*' when MEDX_ENVIRONMENT is not 'dev'; list the origins")
        if len(self.jwt_secret) < 32:
            raise ValueError("MEDX_JWT_SECRET must be at least 32 characters")
        livekit = (self.livekit_url, self.livekit_api_key, self.livekit_api_secret)
        if any(livekit) and not all(livekit):
            raise ValueError("set all of MEDX_LIVEKIT_URL, MEDX_LIVEKIT_API_KEY and MEDX_LIVEKIT_API_SECRET, or none")
        if not self.dev and not all(livekit):
            raise ValueError("MEDX_LIVEKIT_URL, _API_KEY and _API_SECRET must be set when MEDX_ENVIRONMENT is not 'dev'")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
