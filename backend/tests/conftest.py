"""Test fixtures.

The suite runs in two modes:

* **unit mode** (default, no database): the pure services are tested directly.
* **integration mode** (``AETHER_TEST_DATABASE_URL`` set): the API is exercised
  against a real PostgreSQL with migrations and Row Level Security applied. The
  isolation tests only mean something in this mode, so they skip otherwise.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator

import pytest

TEST_DATABASE_URL = os.environ.get("AETHER_TEST_DATABASE_URL")
requires_db = pytest.mark.skipif(
    not TEST_DATABASE_URL, reason="set AETHER_TEST_DATABASE_URL to run integration tests"
)


@pytest.fixture(scope="session")
def db_available() -> bool:
    return bool(TEST_DATABASE_URL)


@pytest.fixture(scope="session")
def app():
    """A FastAPI app bound to the test database, with the schema created."""
    if not TEST_DATABASE_URL:
        pytest.skip("set AETHER_TEST_DATABASE_URL to run integration tests")

    os.environ["DATABASE_URL"] = TEST_DATABASE_URL
    os.environ.setdefault("JWT_SECRET", "test-secret-not-for-production")

    from sqlalchemy import create_engine, text

    from app.models import Base

    from tests.db_bootstrap import (
        apply_constraints,
        apply_policies,
        apply_vector_schema,
        try_enable_vector,
    )

    engine = create_engine(TEST_DATABASE_URL, future=True)
    try_enable_vector(engine)
    with engine.begin() as conn:
        Base.metadata.drop_all(conn)
        Base.metadata.create_all(conn)

    # Recreate the policies and triggers that the migration owns.
    apply_vector_schema(engine)
    apply_policies(engine)
    apply_constraints(engine)

    # The app must see the same engine.
    import app.core.database as db_module

    db_module.engine.dispose()
    db_module.engine = create_engine(TEST_DATABASE_URL, future=True)
    db_module.SessionLocal.configure(bind=db_module.engine)

    from app.main import create_app

    yield create_app()

    with engine.begin() as conn:
        Base.metadata.drop_all(conn)
    engine.dispose()


@pytest.fixture
def client(app) -> Iterator:
    from fastapi.testclient import TestClient

    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def unique_email() -> str:
    return f"user-{uuid.uuid4().hex[:12]}@example.com"


@pytest.fixture
def register(client, unique_email):
    """Register a fresh tenant and return its tokens plus headers."""

    def _register(email: str | None = None, password: str = "correct horse battery") -> dict:
        payload = {
            "email": email or unique_email,
            "password": password,
            "tenant_name": f"tenant-{uuid.uuid4().hex[:8]}",
        }
        response = client.post("/api/v1/auth/register", json=payload)
        assert response.status_code == 201, response.text
        body = response.json()
        return {
            "email": payload["email"],
            "password": password,
            "tokens": body,
            "headers": {"Authorization": f"Bearer {body['access_token']}"},
        }

    return _register
