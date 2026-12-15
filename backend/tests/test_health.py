"""Health endpoints distinguish process liveness from dependency readiness."""

from fastapi.testclient import TestClient

import app.main as app_main
from app.core.config import settings
from app.main import create_app


def test_liveness_does_not_require_database(monkeypatch):
    def unavailable():
        raise OSError("database unavailable")

    monkeypatch.setattr("app.main.engine.connect", unavailable)
    response = TestClient(create_app()).get(f"{settings.api_prefix}/health/live")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["dependencies"] == {}


def test_readiness_reports_database_failure_and_returns_503(monkeypatch):
    def unavailable():
        raise OSError("database unavailable")

    monkeypatch.setattr("app.main.engine.connect", unavailable)
    response = TestClient(create_app()).get(f"{settings.api_prefix}/health/ready")

    assert response.status_code == 503
    assert response.json()["status"] == "degraded"
    assert response.json()["dependencies"]["database"] == "unavailable"


def test_legacy_health_route_remains_readiness_compatible(monkeypatch):
    def unavailable():
        raise OSError("database unavailable")

    monkeypatch.setattr("app.main.engine.connect", unavailable)
    response = TestClient(create_app()).get(f"{settings.api_prefix}/health")

    assert response.status_code == 503
    assert response.json()["dependencies"]["database"] == "unavailable"


def test_readiness_succeeds_when_database_is_available(monkeypatch):
    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, _statement):
            return None

    monkeypatch.setattr("app.main.engine.connect", lambda: Connection())
    monkeypatch.setattr(settings, "run_jobs_inline", True)
    monkeypatch.setattr(
        app_main.Redis,
        "from_url",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("Redis should not be checked")),
    )
    response = TestClient(create_app()).get(f"{settings.api_prefix}/health/ready")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["dependencies"]["database"] == "ok"


def test_queued_readiness_returns_503_when_redis_is_unavailable(monkeypatch):
    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, _statement):
            return None

    class UnavailableRedis:
        def ping(self):
            raise OSError("redis unavailable")

        def close(self):
            return None

    monkeypatch.setattr("app.main.engine.connect", lambda: Connection())
    monkeypatch.setattr(settings, "run_jobs_inline", False)
    monkeypatch.setattr(app_main.Redis, "from_url", lambda *_args, **_kwargs: UnavailableRedis())
    response = TestClient(create_app()).get(f"{settings.api_prefix}/health/ready")

    assert response.status_code == 503
    assert response.json()["status"] == "degraded"
    assert response.json()["dependencies"] == {"database": "ok", "redis": "unavailable"}
