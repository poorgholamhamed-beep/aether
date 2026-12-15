"""FastAPI application factory."""

from __future__ import annotations

import logging

from fastapi import FastAPI, Response
from fastapi.middleware.cors import CORSMiddleware
from redis import Redis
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
    if settings.is_production and settings.sandbox_runner_url:
        token = settings.sandbox_runner_token or ""
        if len(token) < 32 or token.startswith("dev-only"):
            raise RuntimeError(
                "refusing to start in production with an unset, short, or development sandbox runner token"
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

    def check_readiness(response: Response | None = None) -> HealthOut:
        database_ok = True
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
        except Exception:  # pragma: no cover - only when the DB is down
            database_ok = False
        dependencies = {"database": "ok" if database_ok else "unavailable"}
        redis_ok = True
        if not settings.run_jobs_inline:
            redis_client = None
            try:
                redis_client = Redis.from_url(
                    settings.redis_url, socket_connect_timeout=1, socket_timeout=1
                )
                redis_client.ping()
            except Exception:  # pragma: no cover - only when Redis is down
                redis_ok = False
            finally:
                if redis_client is not None:
                    try:
                        redis_client.close()
                    except Exception:  # cleanup must not mask the readiness result
                        pass
            dependencies["redis"] = "ok" if redis_ok else "unavailable"
        ready = database_ok and redis_ok
        if response is not None and not ready:
            response.status_code = 503
        return HealthOut(
            status="ok" if ready else "degraded",
            environment=settings.environment,
            platform_version=settings.platform_version,
            policy_version=settings.policy_version,
            dependencies=dependencies,
        )

    @app.get(f"{prefix}/health/live", response_model=HealthOut, tags=["health"])
    def liveness() -> HealthOut:
        return HealthOut(
            status="ok",
            environment=settings.environment,
            platform_version=settings.platform_version,
            policy_version=settings.policy_version,
            dependencies={},
        )

    @app.get(f"{prefix}/health/ready", response_model=HealthOut, tags=["health"])
    def readiness(response: Response) -> HealthOut:
        return check_readiness(response)

    # Preserve the existing route as a readiness-compatible alias.
    @app.get(f"{prefix}/health", response_model=HealthOut, tags=["health"])
    def health(response: Response) -> HealthOut:
        return check_readiness(response)

    return app


app = create_app()
