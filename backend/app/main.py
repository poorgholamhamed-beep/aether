"""FastAPI application factory."""

from __future__ import annotations

import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text

from app.api import assistant, auth, evidence, experiments, optimizer_stream, settings as settings_api
from app.core.config import settings
from app.core.database import engine
from app.schemas import HealthOut

logger = logging.getLogger("aether")

DESCRIPTION = """
Aether is an AI quantum research assistant and hybrid experimentation platform.

Every quantum run is preceded by a classical baseline and a deterministic
constraint decision. A REJECTED or INCONCLUSIVE decision cannot produce a job;
an APPROVED one is the only path to the simulator.
"""


def create_app() -> FastAPI:
    if settings.is_production and settings.jwt_secret.startswith("dev-only"):
        raise RuntimeError(
            "refusing to start in production with the development JWT secret; set JWT_SECRET"
        )

    app = FastAPI(
        title=settings.app_name,
        version=settings.platform_version,
        description=DESCRIPTION,
        docs_url="/docs",
        openapi_url="/openapi.json",
    )

    # The UI is a static page served from its own port, so its origin varies.
    # `allow_origin_regex` covers any local port instead of pinning one.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
        allow_origin_regex=r"http://(localhost|127\.0\.0\.1)(:\d+)?",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    prefix = settings.api_prefix
    app.include_router(auth.router, prefix=prefix)
    app.include_router(experiments.router, prefix=prefix)
    app.include_router(assistant.router, prefix=prefix)
    app.include_router(evidence.router, prefix=prefix)
    app.include_router(settings_api.router, prefix=prefix)
    app.include_router(optimizer_stream.router, prefix=prefix)

    @app.get(f"{prefix}/health", response_model=HealthOut, tags=["health"])
    def health() -> HealthOut:
        database_ok = True
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
        except Exception:  # pragma: no cover - only when the DB is down
            database_ok = False
        return HealthOut(
            status="ok" if database_ok else "degraded",
            environment=settings.environment,
            platform_version=settings.platform_version,
            policy_version=settings.policy_version,
        )

    return app


app = create_app()
