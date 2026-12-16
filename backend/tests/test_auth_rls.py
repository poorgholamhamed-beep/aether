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

from app.core.security import decode_token, hash_password
from app.models import Tenant, User, UserRole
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
        assert decode_token(logged_in.json()["access_token"])["tenant_id"] == decode_token(
            registered.json()["access_token"]
        )["tenant_id"]
    finally:
        app.dependency_overrides.pop(get_session, None)


@pytest.fixture
def app_role_client(app, client, app_role_engine):
    """Use the non-owner role for login requests, preserving the RLS contract."""
    from app.core.database import get_session

    def app_role_session():
        with Session(app_role_engine, autoflush=False, expire_on_commit=False, future=True) as session:
            yield session

    app.dependency_overrides[get_session] = app_role_session
    try:
        yield client
    finally:
        app.dependency_overrides.pop(get_session, None)


@pytest.fixture
def seed_account():
    """Create an account with the privileged test connection, outside request RLS."""
    def seed(email: str, password: str, *, active: bool = True) -> uuid.UUID:
        admin = create_engine(TEST_DATABASE_URL, future=True)
        tenant_id = uuid.uuid4()
        with Session(admin, expire_on_commit=False) as session:
            session.add(Tenant(id=tenant_id, name=f"login-test-{uuid.uuid4().hex[:8]}"))
            session.add(User(
                id=uuid.uuid4(), tenant_id=tenant_id, email=email.lower(),
                role=UserRole.OWNER, hashed_password=hash_password(password), is_active=active,
            ))
            session.commit()
        admin.dispose()
        return tenant_id
    return seed


def test_same_email_and_matching_password_conflicts_without_tokens(app_role_client, seed_account):
    email = f"ambiguous-{uuid.uuid4().hex[:12]}@example.com"
    seed_account(email, "shared password")
    seed_account(email, "shared password")
    response = app_role_client.post(
        "/api/v1/auth/login", json={"email": email, "password": "shared password"}
    )
    assert response.status_code == 409
    assert response.json() == {"detail": "unable to authenticate with these credentials"}
    assert "access_token" not in response.json()
    assert "refresh_token" not in response.json()


def test_same_email_different_passwords_authenticates_unique_tenant(app_role_client, seed_account):
    email = f"distinct-{uuid.uuid4().hex[:12]}@example.com"
    seed_account(email, "password one")
    expected_tenant = seed_account(email, "password two")
    response = app_role_client.post(
        "/api/v1/auth/login", json={"email": email, "password": "password two"}
    )
    assert response.status_code == 200, response.text
    assert decode_token(response.json()["access_token"])["tenant_id"] == str(expected_tenant)


def test_invalid_password_for_duplicate_email_is_unauthorized(app_role_client, seed_account):
    email = f"invalid-{uuid.uuid4().hex[:12]}@example.com"
    seed_account(email, "actual one")
    seed_account(email, "actual two")
    response = app_role_client.post(
        "/api/v1/auth/login", json={"email": email, "password": "neither"}
    )
    assert response.status_code == 401
    assert response.json() == {"detail": "invalid email or password"}
    assert "access_token" not in response.json()


def test_inactive_matching_account_is_unauthorized(app_role_client, seed_account):
    email = f"inactive-{uuid.uuid4().hex[:12]}@example.com"
    seed_account(email, "inactive password", active=False)
    response = app_role_client.post(
        "/api/v1/auth/login", json={"email": email, "password": "inactive password"}
    )
    assert response.status_code == 401
    assert response.json() == {"detail": "invalid email or password"}
    assert "access_token" not in response.json()
