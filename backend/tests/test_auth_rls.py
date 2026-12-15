"""Authentication through the non-owner application role.

The regular API suite connects as the database superuser, which bypasses RLS.
These tests override only the request session so register/login run with the
same privileges the deployed API has.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from tests.conftest import TEST_DATABASE_URL, requires_db

pytestmark = requires_db


@pytest.fixture(scope="module")
def app_role_engine(app):
    role, password = "aether_auth_http_test", "aether_auth_http_pw"
    admin = create_engine(TEST_DATABASE_URL, future=True)
    with admin.begin() as conn:
        conn.execute(
            text(
                f"""
                DO $$
                BEGIN
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') THEN
                        CREATE ROLE {role} LOGIN PASSWORD '{password}'
                            NOSUPERUSER NOBYPASSRLS NOCREATEDB;
                    END IF;
                END
                $$
                """
            )
        )
        conn.execute(text(f"GRANT USAGE ON SCHEMA public TO {role}"))
        conn.execute(
            text(
                f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role}"
            )
        )
        conn.execute(text(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {role}"))
        conn.execute(
            text(f"GRANT EXECUTE ON FUNCTION auth_lookup_user_candidates(text) TO {role}")
        )

    url = make_url(TEST_DATABASE_URL).set(username=role, password=password)
    engine = create_engine(url, future=True)
    yield engine
    engine.dispose()
    admin.dispose()


def test_register_and_login_work_for_the_app_role(app, client, app_role_engine):
    from app.core.database import get_session

    def app_role_session():
        with Session(
            app_role_engine, autoflush=False, expire_on_commit=False, future=True
        ) as session:
            yield session

    app.dependency_overrides[get_session] = app_role_session
    email = f"auth-{uuid.uuid4().hex[:12]}@example.com"
    credentials = {"email": email, "password": "correct horse battery"}

    try:
        registered = client.post("/api/v1/auth/register", json=credentials)
        assert registered.status_code == 201, registered.text

        # The scoped function is executable directly by the app role and returns
        # only the exact email it was given.
        with app_role_engine.connect() as conn:
            rows = conn.execute(
                text("SELECT id FROM auth_lookup_user_candidates(:email)"),
                {"email": email},
            ).all()
            assert len(rows) == 1
            assert conn.execute(
                text("SELECT id FROM auth_lookup_user_candidates(:email)"),
                {"email": "nobody@example.com"},
            ).all() == []

        logged_in = client.post("/api/v1/auth/login", json=credentials)
        assert logged_in.status_code == 200, logged_in.text
        assert logged_in.json()["access_token"]
    finally:
        app.dependency_overrides.pop(get_session, None)