"""Strict configuration and environment guards."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ALLOWED_STAGING_DB_NAMES = {"coldroute_db", "coldroute_verify_db", "coldroute_test_db"}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="COLDROUTE_",
        case_sensitive=False,
        extra="ignore",
    )

    env: str = Field(default="staging")
    project: str = Field(default="coldroute-dev")
    db_name: str = Field(default="coldroute_db")

    database_url: str = Field(
        default="postgresql+psycopg://coldroute_api:local@localhost:5432/coldroute_db"
    )
    amqp_url: str = Field(default="")
    amqp_monitor_url: str = Field(default="")
    amqp_monitor_user: str = Field(default="")
    amqp_monitor_password: str = Field(default="")

    session_secret: str = Field(default="dev-only-override-via-env-not-for-prod")
    allowed_origin: str = Field(default="https://localhost:8447")
    cookie_secure: bool = Field(default=True)
    session_absolute_seconds: int = Field(default=8 * 3600)
    session_idle_seconds: int = Field(default=30 * 60)

    smtp_host: str = Field(default="mailpit")
    smtp_port: int = Field(default=1025)
    smtp_timeout_seconds: float = Field(default=5.0)
    mail_from: str = Field(default="alerts@coldroute.test")
    link_base_url: str = Field(default="https://localhost:8447")

    seed_passwords_file: Path | None = Field(default=None)
    device_secrets_file: Path | None = Field(default=None)

    # Rate limits (per minute)
    device_rate_limit_per_min: int = Field(default=120)
    login_rate_limit_per_min: int = Field(default=20)

    # Worker tuning
    rules_prefetch: int = Field(default=10)
    drain_batch_cap: int = Field(default=100)
    lease_seconds: int = Field(default=30)
    contact_loss_seconds: int = Field(default=60)
    stale_sample_seconds: int = Field(default=30)
    escalation_seconds: int = Field(default=120)
    gap_review_seconds: int = Field(default=60)
    overdue_work_seconds: int = Field(default=120)
    scheduler_poll_seconds: float = Field(default=2.0)
    relay_poll_seconds: float = Field(default=0.5)
    notifier_poll_seconds: float = Field(default=1.0)

    # Telemetry (opt-in only)
    telemetry_enabled: bool = Field(default=False)
    telemetry_endpoint: str = Field(default="")
    telemetry_ca_file: Path | None = Field(default=None)
    telemetry_keys_dir: Path | None = Field(default=None)
    telemetry_queue_limit: int = Field(default=100_000)
    telemetry_sample_seconds: float = Field(default=30.0)
    telemetry_poll_seconds: float = Field(default=2.0)

    @field_validator("env")
    @classmethod
    def _validate_env(cls, v: str) -> str:
        allowed = {"staging", "verify", "test", "ci"}
        if v not in allowed:
            raise ValueError(f"COLDROUTE_ENV must be one of {sorted(allowed)}, got '{v}'")
        return v

    def assert_staging_seed_allowed(self) -> None:
        if self.env not in {"staging", "verify", "test", "ci"}:
            raise RuntimeError(f"Refusing to seed outside staging/verify/test (env={self.env})")
        if self.db_name not in ALLOWED_STAGING_DB_NAMES:
            raise RuntimeError(
                f"Refusing to seed unexpected database '{self.db_name}'. "
                f"Allowed: {sorted(ALLOWED_STAGING_DB_NAMES)}"
            )
        # Also confirm the URL path ends with the declared db_name
        url_db = self.database_url.rsplit("/", 1)[-1].split("?", 1)[0]
        if url_db != self.db_name:
            raise RuntimeError(
                f"Database URL target '{url_db}' does not match COLDROUTE_DB_NAME='{self.db_name}'"
            )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    get_settings.cache_clear()
