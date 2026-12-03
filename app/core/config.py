"""
Application settings loaded from environment / .env.

Keep secrets out of source control — use `.env` locally and `.env.example`
as the documented template.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Self

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Environments that must fail closed (no insecure local defaults).
_DEPLOYED_APP_ENVS = frozenset({"staging", "production", "uat"})
_DEFAULT_DATABASE_URL = (
    "postgresql+psycopg://postgres:postgres@127.0.0.1:5432/empowerx"
)


class Settings(BaseSettings):
    """Central config. Extend as Postgres / Redis / Celery come online."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Runtime environment ---
    app_env: str = Field(
        default="local",
        alias="APP_ENV",
        description="local | staging | uat | production — deployed modes fail closed",
    )
    enable_openapi: bool = Field(
        default=False,
        alias="ENABLE_OPENAPI",
        description="When true, expose /docs /redoc /openapi.json (local opt-in)",
    )

    # --- LLM primary (any supported provider; switch via env) ---
    llm_provider: str = Field(
        default="gemini",
        alias="LLM_PROVIDER",
        description="Primary provider id: gemini | anthropic",
    )
    llm_model: str = Field(
        default="gemini-3.6-flash",
        alias="LLM_MODEL",
        description="Primary model name for findings",
    )
    gemini_api_key: str | None = Field(default=None, alias="GEMINI_API_KEY")
    google_api_key: str | None = Field(default=None, alias="GOOGLE_API_KEY")
    anthropic_api_key: str | None = Field(default=None, alias="ANTHROPIC_API_KEY")

    # Optional fallback (tried once if primary fails; also switchable via env)
    llm_fallback_provider: str | None = Field(
        default=None,
        alias="LLM_FALLBACK_PROVIDER",
    )
    llm_fallback_model: str | None = Field(
        default=None,
        alias="LLM_FALLBACK_MODEL",
    )

    # --- LLM token cost (USD per 1M tokens; human-approved, env-updated) ---
    # Gemini: thinking/reasoning billed at output rate.
    # Anthropic: no separate reasoning meter — keep reasoning_tokens at 0 in usage.
    gemini_input_price_per_million_usd: float = Field(
        default=0.75,
        alias="GEMINI_INPUT_PRICE_PER_MILLION_USD",
    )
    gemini_output_price_per_million_usd: float = Field(
        default=3.75,
        alias="GEMINI_OUTPUT_PRICE_PER_MILLION_USD",
    )
    gemini_cached_input_price_per_million_usd: float = Field(
        default=0.075,
        alias="GEMINI_CACHED_INPUT_PRICE_PER_MILLION_USD",
    )
    # Anthropic: input $2 / output $10 / MTok; cache read $0.10 / MTok.
    anthropic_input_price_per_million_usd: float = Field(
        default=2.0,
        alias="ANTHROPIC_INPUT_PRICE_PER_MILLION_USD",
    )
    anthropic_output_price_per_million_usd: float = Field(
        default=10.0,
        alias="ANTHROPIC_OUTPUT_PRICE_PER_MILLION_USD",
    )
    anthropic_cached_input_price_per_million_usd: float = Field(
        default=0.10,
        alias="ANTHROPIC_CACHED_INPUT_PRICE_PER_MILLION_USD",
    )

    # --- Postgres ---
    database_url: str = Field(
        default=_DEFAULT_DATABASE_URL,
        alias="DATABASE_URL",
    )

    # --- Redis ---
    redis_url: str = Field(
        default="redis://127.0.0.1:6379/0",
        alias="REDIS_URL",
        description="Redis connection URL (db 0 default for app ping / broker)",
    )

    # --- Celery (defaults derive from REDIS_URL when unset) ---
    celery_broker_url: str | None = Field(default=None, alias="CELERY_BROKER_URL")
    celery_result_backend: str | None = Field(default=None, alias="CELERY_RESULT_BACKEND")

    # Local staging for uploaded DICOMs before the worker picks them up
    upload_dir: str = Field(default="uploads", alias="UPLOAD_DIR")

    # Local preprocessed X-ray PNGs (until S3); worker writes, API can read same disk
    preprocess_image_dir: str = Field(
        default="preprocessed",
        alias="PREPROCESS_IMAGE_DIR",
    )

    # Upload limits for POST /radiology/dicom/analyze
    max_dicom_files_per_request: int = Field(default=3, alias="MAX_DICOM_FILES_PER_REQUEST")
    max_dicom_file_size_mb: int = Field(default=10, alias="MAX_DICOM_FILE_SIZE_MB")

    # DICOM scope checks (run on the header, before any pixel decode / LLM call).
    # Placeholders until Clinical confirms — change via env, no code change.
    radiology_allowed_modalities: str = Field(
        default="DX,CR",
        alias="RADIOLOGY_ALLOWED_MODALITIES",
        description=(
            "Comma-separated DICOM Modality codes accepted for analysis "
            "(DX digital radiography, CR computed radiography). Others fail the job."
        ),
    )
    max_dicom_pixels: int = Field(
        default=25_000_000,
        gt=0,
        alias="MAX_DICOM_PIXELS",
        description=(
            "Max Rows x Columns x frames declared in the DICOM header. "
            "Over this the job fails before decoding (decompression-bomb guard)."
        ),
    )

    # Per-attempt HTTP timeout for Gemini / Anthropic findings calls.
    # Celery soft/hard limits remain the worker backstop.
    llm_http_timeout_seconds: float = Field(
        default=120.0,
        alias="LLM_HTTP_TIMEOUT_SECONDS",
        description="Provider HTTP timeout in seconds (default 120)",
    )

    # --- Analyze admission (rate limit + backpressure) ---
    # Placeholder thresholds — tune from staging Hub volume (not clinical constants).
    analyze_rate_limit_per_facility: int = Field(
        default=30,
        alias="ANALYZE_RATE_LIMIT_PER_FACILITY",
        description="Max analyze files per facility per window (0 disables)",
    )
    analyze_rate_limit_window_seconds: int = Field(
        default=3600,
        alias="ANALYZE_RATE_LIMIT_WINDOW_SECONDS",
        description="Rate-limit window in seconds",
    )
    radiology_queue_max_depth: int = Field(
        default=100,
        alias="RADIOLOGY_QUEUE_MAX_DEPTH",
        description="Reject new analyze when radiology queue LLEN >= this (0 disables)",
    )
    radiology_min_free_disk_mb: int = Field(
        default=512,
        alias="RADIOLOGY_MIN_FREE_DISK_MB",
        description="Reject new analyze when free disk on UPLOAD_DIR below this (0 disables)",
    )
    radiology_celery_queue_name: str = Field(
        default="radiology",
        alias="RADIOLOGY_CELERY_QUEUE_NAME",
        description="Celery Redis list key used for queue depth checks",
    )

    # --- Auth (EmpowerX Node → AI; names must match Node .env) ---
    ai_service_key: str | None = Field(
        default=None,
        alias="AI_SERVICE_KEY",
        description="Shared server-to-server key (X-API-Key). Never expose to browsers.",
    )
    jwt_access_secret: str | None = Field(
        default=None,
        alias="JWT_ACCESS_SECRET",
        description="HS256 secret used by Node to sign access JWTs",
    )
    jwt_algorithm: str = Field(
        default="HS256",
        alias="JWT_ALGORITHM",
        description="Must remain HS256; decode always pins HS256 regardless",
    )

    # Comma-separated browser origins allowed by CORS
    cors_origins: str = Field(
        default=(
            "https://devempowerx.io,"
            "https://uatempowerx.io,"
            "https://ai.uatempowerx.io,"
            "http://localhost:3001,"
            "http://localhost:3000"
        ),
        alias="CORS_ORIGINS",
    )

    @model_validator(mode="after")
    def _fail_closed_when_deployed(self) -> Self:
        """Refuse insecure defaults outside local development."""
        env = (self.app_env or "").strip().lower()
        if env not in _DEPLOYED_APP_ENVS:
            return self

        problems: list[str] = []
        db = (self.database_url or "").strip()
        if (
            not db
            or db == _DEFAULT_DATABASE_URL
            or "postgres:postgres@" in db
        ):
            problems.append("DATABASE_URL must be set to a non-default value")

        if not (self.ai_service_key or "").strip():
            problems.append("AI_SERVICE_KEY is required")

        if not (self.jwt_access_secret or "").strip():
            problems.append("JWT_ACCESS_SECRET is required")

        if (self.jwt_algorithm or "").strip().upper() != "HS256":
            problems.append("JWT_ALGORITHM must be HS256")

        provider = (self.llm_provider or "").strip().lower()
        if provider == "gemini" and not self.resolved_gemini_api_key:
            problems.append("GEMINI_API_KEY (or GOOGLE_API_KEY) is required")
        elif provider == "anthropic" and not (self.anthropic_api_key or "").strip():
            problems.append("ANTHROPIC_API_KEY is required")

        fallback = (self.llm_fallback_provider or "").strip().lower()
        if fallback == "gemini" and not self.resolved_gemini_api_key:
            problems.append(
                "GEMINI_API_KEY (or GOOGLE_API_KEY) is required for LLM_FALLBACK_PROVIDER"
            )
        elif fallback == "anthropic" and not (self.anthropic_api_key or "").strip():
            problems.append("ANTHROPIC_API_KEY is required for LLM_FALLBACK_PROVIDER")

        if problems:
            # Never include secret values in the error text.
            raise ValueError(
                f"Invalid settings for APP_ENV={env}: " + "; ".join(problems)
            )
        return self

    @property
    def is_deployed_env(self) -> bool:
        """True when APP_ENV is staging / uat / production."""
        return (self.app_env or "").strip().lower() in _DEPLOYED_APP_ENVS

    @property
    def allowed_modalities_set(self) -> frozenset[str]:
        """Parsed RADIOLOGY_ALLOWED_MODALITIES (upper-case, no blanks)."""
        return frozenset(
            code.strip().upper()
            for code in self.radiology_allowed_modalities.split(",")
            if code.strip()
        )

    @property
    def cors_origins_list(self) -> list[str]:
        """Parsed CORS origins (no trailing slashes)."""
        return [
            origin.strip().rstrip("/")
            for origin in self.cors_origins.split(",")
            if origin.strip()
        ]

    @property
    def resolved_gemini_api_key(self) -> str | None:
        """Prefer GEMINI_API_KEY, fall back to GOOGLE_API_KEY."""
        return self.gemini_api_key or self.google_api_key

    def gemini_token_cost_rates(self):
        """Human-approved USD rates for Gemini token cost estimates."""
        from app.modules.radiology.token_cost import TokenCostRates

        return TokenCostRates.from_floats(
            input_per_million_usd=self.gemini_input_price_per_million_usd,
            output_per_million_usd=self.gemini_output_price_per_million_usd,
            cached_input_per_million_usd=self.gemini_cached_input_price_per_million_usd,
        )

    def anthropic_token_cost_rates(self):
        """Human-approved USD rates for Anthropic token cost estimates."""
        from app.modules.radiology.token_cost import TokenCostRates

        return TokenCostRates.from_floats(
            input_per_million_usd=self.anthropic_input_price_per_million_usd,
            output_per_million_usd=self.anthropic_output_price_per_million_usd,
            cached_input_per_million_usd=self.anthropic_cached_input_price_per_million_usd,
        )

    def token_cost_rates_for_model(self, model: str | None):
        """Pick Gemini vs Anthropic rates from the concrete model id."""
        name = (model or "").strip().lower()
        if "claude" in name or name.startswith("anthropic"):
            return self.anthropic_token_cost_rates()
        return self.gemini_token_cost_rates()

    @property
    def resolved_celery_broker_url(self) -> str:
        return self.celery_broker_url or self.redis_url

    @property
    def resolved_celery_result_backend(self) -> str:
        """Prefer explicit backend; else Redis DB 1 (keep broker on DB 0)."""
        if self.celery_result_backend:
            return self.celery_result_backend
        url = self.redis_url.rstrip("/")
        if url.endswith("/0"):
            return url[:-1] + "1"
        return f"{url}/1"


@lru_cache
def get_settings() -> Settings:
    return Settings()
