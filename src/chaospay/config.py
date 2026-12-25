"""Configuration, read once from environment variables."""

from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    """All settings use the ``CHAOSPAY_`` prefix, e.g. ``CHAOSPAY_DATABASE_URL``."""

    # Validation errors normally quote the input, which would put passwords in the logs.
    model_config = SettingsConfigDict(
        env_prefix="CHAOSPAY_", extra="ignore", hide_input_in_errors=True
    )

    # The API and worker connect with a least-privilege role; migrations use the owner.
    database_url: SecretStr
    migration_database_url: SecretStr | None = None
    db_pool_min: int = Field(default=2, ge=1)
    db_pool_max: int = Field(default=20, ge=1)
    db_statement_timeout_ms: int = Field(default=15_000, ge=100)

    admin_token: SecretStr = Field(min_length=16)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    # Set to true when the dashboard is served over HTTPS.
    secure_cookies: bool = False

    # "host" or "host:port" entries. Empty means no webhook can be registered or sent.
    webhook_allowed_hosts: Annotated[frozenset[str], NoDecode] = frozenset()
    webhook_timeout_s: float = Field(default=5.0, gt=0, le=60)
    webhook_max_attempts: int = Field(default=8, ge=1, le=50)
    webhook_backoff_base_s: float = Field(default=1.0, gt=0)
    webhook_backoff_cap_s: float = Field(default=300.0, gt=0)
    worker_batch_size: int = Field(default=20, ge=1, le=500)
    worker_poll_interval_s: float = Field(default=0.25, gt=0)
    worker_lease_s: float = Field(default=30.0, gt=0)
    # Touched after every healthy work cycle, for container health checks.
    worker_heartbeat_file: Path | None = None

    idempotency_ttl_hours: int = Field(default=24, ge=1)

    @field_validator("webhook_allowed_hosts", mode="before")
    @classmethod
    def _split_hosts(cls, value: object) -> object:
        if isinstance(value, str):
            return frozenset(h.strip().lower() for h in value.split(",") if h.strip())
        return value

    @field_validator("worker_lease_s")
    @classmethod
    def _lease_outlives_request(cls, value: float, info: object) -> float:
        timeout = getattr(info, "data", {}).get("webhook_timeout_s", 0)
        if value <= timeout:
            raise ValueError("worker_lease_s must be longer than webhook_timeout_s")
        return value


@lru_cache
def get_settings() -> Settings:
    return Settings()  # values come from the environment
