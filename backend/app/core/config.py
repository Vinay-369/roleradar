"""
Central application configuration.
All environment-dependent values live here — never hardcode secrets,
model names, or provider choices elsewhere in the codebase.
"""
from functools import lru_cache
from pathlib import Path
from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env", "backend/.env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- App ---
    APP_NAME: str = "RoleRadar"
    ENV: str = "development"
    DEBUG: bool = True
    API_PREFIX: str = "/api"
    LOG_LEVEL: str = "INFO"

    # --- CORS ---
    CORS_ORIGINS: list[str] = ["http://localhost:5173"]

    # --- Auth ---
    JWT_SECRET: str = "change-me-in-env"
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24  # 24h, fine for an FYP demo

    # --- Rate Limiting ---
    RATE_LIMITING_ENABLED: bool = True
    AUTH_RATE_LIMIT_MAX_REQUESTS: int = 10
    AUTH_RATE_LIMIT_WINDOW_SECONDS: int = 60

    # --- Database ---
    MONGO_URI: str = "mongodb://localhost:27017"
    MONGO_DB_NAME: str = "roleradar"
    MONGO_SERVER_SELECTION_TIMEOUT_MS: int = 5_000
    MONGO_CONNECT_TIMEOUT_MS: int = 5_000
    MONGO_MAX_POOL_SIZE: int = 100
    MONGO_MIN_POOL_SIZE: int = 0

    # --- File storage ---
    UPLOAD_DIR: str = "./storage/uploads"
    GENERATED_DIR: str = "./storage/generated"
    MAX_UPLOAD_MB: int = 5

    # --- Runtime AI (provider-agnostic) ---
    # AI_PROVIDER selects which implementation AIService delegates to.
    # Business logic NEVER imports a provider directly — only AIService.
    AI_PROVIDER: str = "cloud_fallback"  # "ollama" | "lmstudio" | "cloud_fallback"

    OLLAMA_BASE_URL: str = "http://localhost:11434"
    OLLAMA_NUM_THREAD: int | None = Field(default=None, ge=1)
    OLLAMA_MODEL: str = "phi4-mini:latest"  # Fast, accurate local model
    OLLAMA_CHAT_MODEL: str | None = None  # Uses OLLAMA_MODEL or auto-detects available installed model
    OLLAMA_AUTO_START: bool = False
    COPILOT_MODEL: str | None = None
    LMSTUDIO_BASE_URL: str = "http://localhost:1234/v1"
    LMSTUDIO_MODEL: str = "local-model"

    # Local Copilot only. Leave unset to prevent sending local chats to Gemini.
    COPILOT_GEMINI_FALLBACK_SECONDS: float | None = Field(default=None, gt=0)
    CLOUD_FALLBACK_PROVIDER: str | None = None  # "gemini" | "openai"
    CLOUD_FALLBACK_API_KEY: str | None = None
    CLOUD_FALLBACK_MODEL: str | None = None
    CLOUD_PRIMARY_BACKUP_PROVIDER: str | None = None  # "ollama" for local offline backup

    AI_REQUEST_TIMEOUT_SECONDS: int = 300
    COPILOT_REQUEST_TIMEOUT_SECONDS: int = 45
    AI_MAX_RETRIES: int = 2  # for JSON-repair retry loop

    # --- Job sources ---
    # "curated": only the seeded demo dataset (default — works with zero
    #   external config, matches the originally tested/demoed behavior).
    # "hybrid": also fetches real listings from Adzuna and merges them in.
    JOB_SOURCE_MODE: str = "direct_ats"
    JOB_REFRESH_INTERVAL_MINUTES: int = 360
    JOB_REFRESH_TIMEOUT_SECONDS: float = 75.0
    JOB_PROVIDER_SYNC_TIMEOUT_SECONDS: float = 25.0
    JOB_PROVIDER_BOARD_CONCURRENCY: int = 8
    # Optional live aggregator lane for fresher and internship coverage. It is
    # opt-in because aggregator URLs are disclosed redirects, not direct ATS
    # requisitions, and should be reviewed for regional relevance.
    PUBLIC_AGGREGATORS_ENABLED: bool = False
    PUBLIC_AGGREGATOR_REFRESH_INTERVAL_MINUTES: int = 180
    REMOTIVE_ENABLED: bool = True
    ARBEITNOW_ENABLED: bool = True
    GREENHOUSE_ENABLED: bool = True
    GREENHOUSE_COMPANIES: str = ""
    GREENHOUSE_REQUEST_TIMEOUT_SECONDS: int = 15
    LEVER_ENABLED: bool = True
    LEVER_COMPANIES: str = ""
    LEVER_REQUEST_TIMEOUT_SECONDS: int = 15
    SMARTRECRUITERS_ENABLED: bool = True
    SMARTRECRUITERS_COMPANIES: str = ""
    SMARTRECRUITERS_REQUEST_TIMEOUT_SECONDS: int = 15
    SMARTRECRUITERS_DETAIL_ENRICHMENT_LIMIT: int = 100
    SMARTRECRUITERS_DETAIL_REQUEST_INTERVAL_SECONDS: float = 0.2
    SMARTRECRUITERS_DETAIL_REQUEST_TIMEOUT_SECONDS: float = 5.0
    SMARTRECRUITERS_COUNTRY: str = "in"
    ASHBY_ENABLED: bool = True
    ASHBY_COMPANIES: str = ""
    ASHBY_REQUEST_TIMEOUT_SECONDS: int = 15

    # Legacy aggregator credentials are retained for local adapter tests only.
    # The production synchronization path does not call these providers.
    ADZUNA_APP_ID: str | None = None
    ADZUNA_APP_KEY: str | None = None
    ADZUNA_COUNTRY: str = "in"
    ADZUNA_RESULTS_PER_QUERY: int = 30
    EMBEDDING_PROVIDER: str = "sentence_transformer"  # "sentence_transformer" | "tfidf"
    EMBEDDING_MODEL: str = "all-MiniLM-L6-v2"

    # --- Live Job & Internship Aggregators ---
    # JSearch (Google for Jobs via RapidAPI) - Rich salary, stipend, and application end dates
    JSEARCH_ENABLED: bool = True
    JSEARCH_RAPIDAPI_KEY: str | None = None
    JSEARCH_RESULTS_PER_QUERY: int = 30

    # Jooble (Global and Indian job search aggregator)
    JOOBLE_ENABLED: bool = True
    JOOBLE_API_KEY: str | None = None

    @model_validator(mode="after")
    def validate_production_secrets(self) -> "Settings":
        if self.AI_PROVIDER in ("ollama", "lmstudio") and self.COPILOT_GEMINI_FALLBACK_SECONDS is not None:
            if self.COPILOT_GEMINI_FALLBACK_SECONDS >= self.COPILOT_REQUEST_TIMEOUT_SECONDS:
                raise ValueError("Gemini fallback must start before the Copilot timeout.")
            if (self.CLOUD_FALLBACK_PROVIDER or "").lower() != "gemini" or not (self.CLOUD_FALLBACK_API_KEY or "").strip():
                raise ValueError("Copilot fallback requires the Gemini provider and a server-side API key.")
        if self.JOB_REFRESH_INTERVAL_MINUTES < 0:
            raise ValueError("JOB_REFRESH_INTERVAL_MINUTES must be zero or greater.")
        if self.PUBLIC_AGGREGATOR_REFRESH_INTERVAL_MINUTES < 0:
            raise ValueError("PUBLIC_AGGREGATOR_REFRESH_INTERVAL_MINUTES must be zero or greater.")
        if self.MONGO_SERVER_SELECTION_TIMEOUT_MS <= 0 or self.MONGO_CONNECT_TIMEOUT_MS <= 0:
            raise ValueError("MongoDB timeout settings must be greater than zero.")
        if self.MONGO_MAX_POOL_SIZE < 1 or self.MONGO_MIN_POOL_SIZE < 0:
            raise ValueError("MongoDB pool settings are invalid.")
        if self.MONGO_MIN_POOL_SIZE > self.MONGO_MAX_POOL_SIZE:
            raise ValueError("MONGO_MIN_POOL_SIZE cannot exceed MONGO_MAX_POOL_SIZE.")
        if self.MAX_UPLOAD_MB < 1:
            raise ValueError("MAX_UPLOAD_MB must be at least 1.")
        if self.ENV.lower() == "production":
            insecure_defaults = {
                "change-me-in-env",
                "replace-with-a-long-random-string",
                "secret",
                "test",
                "",
            }
            raw_secret = (self.JWT_SECRET or "").strip()
            if not raw_secret or raw_secret in insecure_defaults or len(raw_secret) < 32:
                raise ValueError(
                    "Production configuration error: A strong, non-default JWT_SECRET "
                    "environment variable must be configured when ENV=production."
                )
            # Production mode enforces debug=False
            self.DEBUG = False
        return self


@lru_cache
def get_settings() -> Settings:
    secret_dir = Path("/run/secrets")
    return Settings(_secrets_dir=secret_dir if secret_dir.is_dir() else None)
