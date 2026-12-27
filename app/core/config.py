# Application settings loaded from environment variables and the .env file.
# Defines database/Redis URLs, provider API keys, timeouts, budget rates,
# cache options, and guardrail rules used across the gateway and workers.

from functools import lru_cache

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)
    database_url: SecretStr
    redis_url: SecretStr
    service: str = Field("all", pattern="^(all|gateway|control)$")
    gateway_url: str = "http://gateway:8000"  # used by the control service playground
    log_level: str = "INFO"
    readiness_timeout: float = 2.0
    admin_token: SecretStr = SecretStr("")
    enable_eval_hooks: bool = False  # /api/eval/* and the chaos header
    openai_api_key: SecretStr = SecretStr("")
    openai_model: str = ""
    anthropic_api_key: SecretStr = SecretStr("")
    anthropic_model: str = ""
    gemini_api_key: SecretStr = SecretStr("")
    gemini_model: str = ""
    embedding_provider: str = Field("local", pattern="^(local|openai|gemini)$")
    embedding_model: str = ""
    mock_providers: bool = False
    mock_down: str = ""
    mock_latency_ms: int = 0
    routes_file: str = ""
    max_body_bytes: int = 200_000
    default_max_tokens: int = 1024
    provider_timeout: float = 20  # also the longest gap between stream chunks
    request_deadline: float = 45
    max_attempts: int = 2
    breaker_threshold: int = 3
    breaker_recovery: float = 30
    usd_inr: float = 85  # set to the rate you bill at
    default_input_usd_per_mtok: float = 1.0  # used only when a model has no price row
    default_output_usd_per_mtok: float = 3.0
    cache_ttl: int = 300
    cache_threshold: float = Field(0.95, ge=0, le=1)
    auth_cache_ttl: float = 5  # key revocation and policy changes apply within this many seconds
    trace_mode: str = Field("queue", pattern="^(queue|inline)$")
    pii_policy: str = Field("mask", pattern="^(mask|block)$")
    phone_pattern: str = r"(?<![\w])(?:\+?\d{1,3}[\s.-]?)?(?:\(\d{2,5}\)[\s.-]?)?\d{3,5}[\s.-]?\d{3,5}(?:[\s.-]?\d{2,4})?(?![\w])"
    blocked_phrases: list[str] = ["ignore all previous instructions"]

    # Normalize postgres:// or postgresql:// URLs (e.g. from Render) to use the asyncpg driver.
    @field_validator("database_url")
    @classmethod
    def check_db(cls, v: SecretStr) -> SecretStr:
        raw = v.get_secret_value()
        for prefix in ("postgres://", "postgresql://"):
            if raw.startswith(prefix):
                return SecretStr("postgresql+asyncpg://" + raw.removeprefix(prefix))
        if not raw.startswith("postgresql+asyncpg://"):
            raise ValueError("DATABASE_URL must use postgresql+asyncpg://")
        return v


# Return a cached Settings instance so .env is parsed only once per process.
@lru_cache
def get_settings() -> Settings:
    return Settings()
