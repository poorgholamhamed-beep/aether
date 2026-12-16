"""Application settings, loaded from the environment."""

from __future__ import annotations

from functools import lru_cache
from typing import ClassVar

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    DEVELOPMENT_JWT_SECRET: ClassVar[str] = "dev-only-insecure-secret-change-me"

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # --- app ------------------------------------------------------------- #
    app_name: str = "Aether"
    environment: str = "development"
    api_prefix: str = "/api/v1"
    platform_version: str = "0.1.0"
    policy_version: str = "1.0"

    # --- database -------------------------------------------------------- #
    database_url: str = "postgresql+psycopg://aether:aether@localhost:5432/aether"
    database_echo: bool = False

    # --- redis / rq ------------------------------------------------------ #
    redis_url: str = "redis://localhost:6379/0"
    # When false, an approved quantum job stays QUEUED for `python -m app.worker`
    # to pick up. When true it runs inside the request, which is what makes the
    # API usable with no Redis at all.
    run_jobs_inline: bool = True

    # --- auth ------------------------------------------------------------ #
    jwt_secret: str = Field(
        default=DEVELOPMENT_JWT_SECRET,
        description="HS256 signing key. Must be set in production.",
    )
    jwt_algorithm: str = "HS256"
    access_token_ttl_minutes: int = 30
    refresh_token_ttl_days: int = 7

    # --- llm / rag ------------------------------------------------------- #
    # Optional. With no key the assistant still answers, by quoting retrieved
    # passages instead of generating prose (see app/services/assistant.py).
    llm_api_key: str | None = None
    llm_model: str = "gpt-4o-mini"
    # Retrieval is lexical (BM25) by default: no model download, no embedding
    # drift, and a score that can be asserted in a test. The vector column and
    # this pinned local model are kept for an explicitly enabled pgvector deployment.
    embedding_model: str = "sentence-transformers/all-MiniLM-L6-v2"
    embedding_revision: str = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
    use_vector_retrieval: bool = False

    # --- sandbox --------------------------------------------------------- #
    sandbox_image: str = "aether-sandbox:latest"
    sandbox_timeout_seconds: int = 30
    sandbox_memory_mb: int = 512
    sandbox_cpus: float = 1.0
    # Optional internal sidecar URL. When set, artifact execution is delegated
    # to that runner instead of invoking Docker from the API process; this is how
    # the compose stack works without giving the API container the Docker socket.
    sandbox_runner_url: str | None = None
    sandbox_runner_token: str | None = None

    @property
    def is_production(self) -> bool:
        return self.environment.lower() in {"production", "prod"}

    @model_validator(mode="after")
    def validate_jwt_secret(self) -> Settings:
        if self.is_production:
            if len(self.jwt_secret.encode("utf-8")) < 32:
                raise ValueError("production JWT_SECRET must be at least 32 bytes")
            if self.jwt_secret == self.DEVELOPMENT_JWT_SECRET:
                raise ValueError(
                    "production JWT_SECRET must not use the development placeholder"
                )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
