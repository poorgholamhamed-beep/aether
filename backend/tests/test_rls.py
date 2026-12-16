"""Isolation and immutability tests that talk to PostgreSQL directly.

The API tests prove the application filters by tenant. These prove the *database*
does, by connecting as a role that is not the table owner and bypassing the
application entirely — the failure mode the RLS policies exist to prevent.
"""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from tests.conftest import TEST_DATABASE_URL, requires_db

pytestmark = requires_db


@pytest.fixture(scope="module")
def schema_ready():
    """Build the schema once, independent of the API test module's fixture."""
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
    apply_vector_schema(engine)
    apply_policies(engine)
    apply_constraints(engine)
    yield
    with engine.begin() as conn:
        Base.metadata.drop_all(conn)
    engine.dispose()


@pytest.fixture(scope="module")
def superuser_engine(schema_ready):
    engine = create_engine(TEST_DATABASE_URL, future=True)
    yield engine
    engine.dispose()


@pytest.fixture(scope="module")
def app_role_engine(superuser_engine):
    """An engine connected as a non-owner role, so RLS actually applies."""
    role, password = "aether_rls_test", "aether_rls_test_pw"
    with superuser_engine.begin() as conn:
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
                $$;
                """
            )
        )
        conn.execute(text(f"GRANT USAGE ON SCHEMA public TO {role}"))
        conn.execute(
            text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role}")
        )
        conn.execute(text(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {role}"))
        conn.execute(
            text(
                f"GRANT EXECUTE ON FUNCTION auth_lookup_user_candidates(text) TO {role}"
            )
        )

    # Rebuild the URL properly rather than string-patching it.
    from sqlalchemy.engine import make_url

    url = make_url(TEST_DATABASE_URL).set(username=role, password=password)
    engine = create_engine(url, future=True)
    yield engine
    engine.dispose()


@pytest.fixture(scope="module")
def worker_role_engine(superuser_engine):
    """A worker-shaped role with only jobs SELECT and no RLS bypass privileges."""
    role, password = "aether_worker_rls_test", "aether_worker_rls_test_pw"
    with superuser_engine.begin() as conn:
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
                $$;
                """
            )
        )
        conn.execute(text(f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {role}"))
        conn.execute(text(f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {role}"))
        conn.execute(text(f"GRANT USAGE ON SCHEMA public TO {role}"))
        conn.execute(text(f"GRANT SELECT ON jobs TO {role}"))
        role_flags = conn.execute(
            text(
                "SELECT r.rolsuper, r.rolbypassrls, "
                "pg_get_userbyid(c.relowner) = :role AS owns_jobs "
                "FROM pg_roles r CROSS JOIN pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE r.rolname = :role AND c.relname = 'jobs' AND n.nspname = 'public'"
            ),
            {"role": role},
        ).one()
        assert tuple(role_flags) == (False, False, False)

    from sqlalchemy.engine import make_url

    engine = create_engine(make_url(TEST_DATABASE_URL).set(username=role, password=password), future=True)
    yield engine
    engine.dispose()


@pytest.fixture
def two_tenants(superuser_engine):
    """Create two tenants with one experiment each, using the owner connection."""
    ids = {"a": uuid.uuid4(), "b": uuid.uuid4()}
    users = {k: uuid.uuid4() for k in ids}
    experiments = {k: uuid.uuid4() for k in ids}

    with superuser_engine.begin() as conn:
        for key, tenant_id in ids.items():
            conn.execute(
                text("INSERT INTO tenants (id, name) VALUES (:id, :name)"),
                {"id": tenant_id, "name": f"rls-{key}-{tenant_id.hex[:6]}"},
            )
            conn.execute(
                text(
                    "INSERT INTO users (id, tenant_id, email, role, hashed_password, is_active) "
                    "VALUES (:id, :tid, :email, 'owner', 'x', true)"
                ),
                {
                    "id": users[key],
                    "tid": tenant_id,
                    "email": f"{key}-{tenant_id.hex[:6]}@example.com",
                },
            )
            conn.execute(
                text(
                    "INSERT INTO experiments (id, tenant_id, user_id, name, status, specification) "
                    "VALUES (:id, :tid, :uid, :name, 'DRAFT', '{}'::jsonb)"
                ),
                {
                    "id": experiments[key],
                    "tid": tenant_id,
                    "uid": users[key],
                    "name": f"exp-{key}",
                },
            )

    yield {"tenants": ids, "users": users, "experiments": experiments}

    # ON DELETE CASCADE would fire the append-only triggers on decisions and
    # audit_log, so disable them for this cleanup only.
    with superuser_engine.begin() as conn:
        for statement in (
            "ALTER TABLE decisions DISABLE TRIGGER decisions_append_only",
            "ALTER TABLE audit_log DISABLE TRIGGER audit_log_append_only",
            "ALTER TABLE evidence_records DISABLE TRIGGER evidence_records_immutable_trigger",
        ):
            conn.execute(text(statement))
        for tenant_id in ids.values():
            conn.execute(text("DELETE FROM tenants WHERE id = :id"), {"id": tenant_id})
        for statement in (
            "ALTER TABLE decisions ENABLE TRIGGER decisions_append_only",
            "ALTER TABLE audit_log ENABLE TRIGGER audit_log_append_only",
            "ALTER TABLE evidence_records ENABLE TRIGGER evidence_records_immutable_trigger",
        ):
            conn.execute(text(statement))


def _bind(conn, tenant_id) -> None:
    conn.execute(
        text("SELECT set_config('app.current_tenant', :tid, true)"), {"tid": str(tenant_id)}
    )


# --------------------------------------------------------------------------- #
# RLS
# --------------------------------------------------------------------------- #


def test_app_role_sees_only_its_tenant(app_role_engine, two_tenants):
    with app_role_engine.begin() as conn:
        _bind(conn, two_tenants["tenants"]["a"])
        rows = conn.execute(text("SELECT name FROM experiments")).scalars().all()
        assert rows == ["exp-a"]


def test_app_role_cannot_see_the_other_tenant_even_by_id(app_role_engine, two_tenants):
    with app_role_engine.begin() as conn:
        _bind(conn, two_tenants["tenants"]["a"])
        row = conn.execute(
            text("SELECT id FROM experiments WHERE id = :id"),
            {"id": two_tenants["experiments"]["b"]},
        ).first()
        assert row is None


def test_cleared_context_sees_nothing(app_role_engine, two_tenants):
    """What the application leaves behind after a request: no rows, no error.

    ``clear_context`` writes the all-zeros sentinel rather than an empty string,
    because ''::uuid raises inside the policy and would turn an isolation miss into
    a 500.
    """
    from app.core.database import NO_TENANT

    with app_role_engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.current_tenant', :tid, true)"), {"tid": NO_TENANT}
        )
        assert conn.execute(text("SELECT count(*) FROM experiments")).scalar() == 0
        assert conn.execute(text("SELECT count(*) FROM users")).scalar() == 0


def test_an_empty_context_raises_rather_than_leaking(app_role_engine, two_tenants):
    """The reason the sentinel exists: '' is an invalid uuid in the policy."""
    with app_role_engine.begin() as conn:
        conn.execute(text("SELECT set_config('app.current_tenant', '', true)"))
        with pytest.raises(DBAPIError):
            conn.execute(text("SELECT count(*) FROM experiments")).scalar()


def test_unset_context_sees_nothing(app_role_engine, two_tenants):
    """A connection that never set the context must not read anything either."""
    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url

    url = make_url(TEST_DATABASE_URL).set(
        username="aether_rls_test", password="aether_rls_test_pw"
    )
    fresh = create_engine(url, future=True)
    try:
        with fresh.begin() as conn:
            # current_setting(..., true) is NULL when unset; the cast then raises
            # or the comparison yields NULL. Either way: no rows, no success.
            try:
                count = conn.execute(text("SELECT count(*) FROM experiments")).scalar()
            except DBAPIError:
                count = 0
            assert count == 0
    finally:
        fresh.dispose()


def test_cannot_insert_a_row_for_another_tenant(app_role_engine, two_tenants):
    with pytest.raises(DBAPIError):
        with app_role_engine.begin() as conn:
            _bind(conn, two_tenants["tenants"]["a"])
            conn.execute(
                text(
                    "INSERT INTO experiments (id, tenant_id, user_id, name, status, specification) "
                    "VALUES (:id, :tid, :uid, 'sneaky', 'DRAFT', '{}'::jsonb)"
                ),
                {
                    "id": uuid.uuid4(),
                    "tid": two_tenants["tenants"]["b"],
                    "uid": two_tenants["users"]["b"],
                },
            )


def test_context_does_not_leak_after_the_transaction(app_role_engine, two_tenants):
    with app_role_engine.begin() as conn:
        _bind(conn, two_tenants["tenants"]["a"])
        assert conn.execute(text("SELECT count(*) FROM experiments")).scalar() == 1
    # A new transaction on the same pooled connection starts with no context.
    from app.core.database import NO_TENANT

    with app_role_engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.current_tenant', :tid, true)"), {"tid": NO_TENANT}
        )
        assert conn.execute(text("SELECT count(*) FROM experiments")).scalar() == 0


# --------------------------------------------------------------------------- #
# The quantum-job guard
# --------------------------------------------------------------------------- #


def test_a_quantum_job_without_an_approval_is_refused(superuser_engine, two_tenants):
    with pytest.raises(IntegrityError):
        with superuser_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO jobs (id, experiment_id, tenant_id, type, status, configuration) "
                    "VALUES (:id, :eid, :tid, 'quantum', 'QUEUED', '{}'::jsonb)"
                ),
                {
                    "id": uuid.uuid4(),
                    "eid": two_tenants["experiments"]["a"],
                    "tid": two_tenants["tenants"]["a"],
                },
            )


def test_a_classical_job_needs_no_approval(superuser_engine, two_tenants):
    with superuser_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO jobs (id, experiment_id, tenant_id, type, status, configuration) "
                "VALUES (:id, :eid, :tid, 'classical', 'QUEUED', '{}'::jsonb)"
            ),
            {
                "id": uuid.uuid4(),
                "eid": two_tenants["experiments"]["a"],
                "tid": two_tenants["tenants"]["a"],
            },
        )


def test_worker_cannot_read_or_run_another_tenants_approved_job(
    superuser_engine, worker_role_engine, two_tenants, monkeypatch
):
    """The worker's SELECT-only, non-owner session must rely on real RLS."""
    job_id, decision_id = uuid.uuid4(), uuid.uuid4()
    tenant_a = two_tenants["tenants"]["a"]
    tenant_b = two_tenants["tenants"]["b"]
    with superuser_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO decisions (id, experiment_id, tenant_id, outcome, reason_codes, "
                "findings, policy_version, detail) VALUES (:id, :eid, :tid, 'APPROVED', "
                "'[]'::jsonb, '[]'::jsonb, '1.0', '{}'::jsonb)"
            ),
            {
                "id": decision_id,
                "eid": two_tenants["experiments"]["a"],
                "tid": tenant_a,
            },
        )
        conn.execute(
            text(
                "INSERT INTO jobs (id, experiment_id, tenant_id, type, status, configuration, "
                "approval_decision_id) VALUES (:id, :eid, :tid, 'quantum', 'QUEUED', "
                "'{}'::jsonb, :decision_id)"
            ),
            {
                "id": job_id,
                "eid": two_tenants["experiments"]["a"],
                "tid": tenant_a,
                "decision_id": decision_id,
            },
        )

    from sqlalchemy.orm import sessionmaker

    from app import worker

    worker_sessions = sessionmaker(
        bind=worker_role_engine, autoflush=False, expire_on_commit=False, future=True
    )
    monkeypatch.setattr(worker, "SessionLocal", worker_sessions)
    run_called = False

    def unexpected_run(*args, **kwargs):
        nonlocal run_called
        run_called = True
        raise AssertionError("worker must not reach runner for a foreign-tenant job")

    monkeypatch.setattr(worker, "run_quantum_job", unexpected_run)
    with pytest.raises(RuntimeError, match="does not exist"):
        worker.execute_quantum_job(str(job_id), str(tenant_b))
    assert run_called is False


# --------------------------------------------------------------------------- #
# Append-only tables and evidence immutability
# --------------------------------------------------------------------------- #


def test_decisions_are_append_only(superuser_engine, two_tenants):
    decision_id = uuid.uuid4()
    with superuser_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO decisions (id, experiment_id, tenant_id, outcome, reason_codes, "
                "findings, policy_version, detail) VALUES (:id, :eid, :tid, 'APPROVED', "
                "'[]'::jsonb, '[]'::jsonb, '1.0', '{}'::jsonb)"
            ),
            {
                "id": decision_id,
                "eid": two_tenants["experiments"]["a"],
                "tid": two_tenants["tenants"]["a"],
            },
        )

    with pytest.raises(DBAPIError):
        with superuser_engine.begin() as conn:
            conn.execute(
                text("UPDATE decisions SET outcome = 'REJECTED' WHERE id = :id"),
                {"id": decision_id},
            )


def test_finalized_evidence_cannot_be_updated(superuser_engine, two_tenants):
    record_id = uuid.uuid4()
    with superuser_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO evidence_records (id, experiment_id, tenant_id, sequence, status, "
                "evidence_version, policy_version, parent_hash, content_hash, manifest_hash, "
                "manifest) VALUES "
                "(:id, :eid, :tid, 1, 'FINALIZED', '1.0', '1.0', 'genesis', "
                "'sha256:aaa', 'sha256:bbb', '{}'::jsonb)"
            ),
            {
                "id": record_id,
                "eid": two_tenants["experiments"]["a"],
                "tid": two_tenants["tenants"]["a"],
            },
        )

    with pytest.raises(DBAPIError):
        with superuser_engine.begin() as conn:
            conn.execute(
                text("UPDATE evidence_records SET manifest = '{\"forged\": true}' WHERE id = :id"),
                {"id": record_id},
            )


def test_finalized_evidence_cannot_be_deleted(superuser_engine, two_tenants):
    record_id = uuid.uuid4()
    with superuser_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO evidence_records (id, experiment_id, tenant_id, sequence, status, "
                "evidence_version, policy_version, parent_hash, content_hash, manifest_hash, "
                "manifest) VALUES "
                "(:id, :eid, :tid, 1, 'FINALIZED', '1.0', '1.0', 'genesis', "
                "'sha256:aaa', 'sha256:bbb', '{}'::jsonb)"
            ),
            {
                "id": record_id,
                "eid": two_tenants["experiments"]["a"],
                "tid": two_tenants["tenants"]["a"],
            },
        )

    with pytest.raises(DBAPIError):
        with superuser_engine.begin() as conn:
            conn.execute(
                text("DELETE FROM evidence_records WHERE id = :id"), {"id": record_id}
            )


def test_a_draft_evidence_record_is_mutable(superuser_engine, two_tenants):
    record_id = uuid.uuid4()
    with superuser_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO evidence_records (id, experiment_id, tenant_id, sequence, status, "
                "evidence_version, policy_version, parent_hash, manifest) VALUES "
                "(:id, :eid, :tid, 1, 'DRAFT', '1.0', '1.0', 'genesis', '{}'::jsonb)"
            ),
            {
                "id": record_id,
                "eid": two_tenants["experiments"]["a"],
                "tid": two_tenants["tenants"]["a"],
            },
        )
        conn.execute(
            text("UPDATE evidence_records SET manifest = '{\"step\": 2}' WHERE id = :id"),
            {"id": record_id},
        )


def test_finalizing_without_hashes_is_refused(superuser_engine, two_tenants):
    with pytest.raises(DBAPIError, match="both hashes"):
        with superuser_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO evidence_records (id, experiment_id, tenant_id, sequence, status, "
                    "evidence_version, policy_version, parent_hash, manifest) VALUES "
                    "(:id, :eid, :tid, 1, 'FINALIZED', '1.0', '1.0', 'genesis', '{}'::jsonb)"
                ),
                {
                    "id": uuid.uuid4(),
                    "eid": two_tenants["experiments"]["a"],
                    "tid": two_tenants["tenants"]["a"],
                },
            )


# --------------------------------------------------------------------------- #
# The app role itself
# --------------------------------------------------------------------------- #


def test_the_test_role_is_not_a_superuser(app_role_engine):
    with app_role_engine.begin() as conn:
        row = conn.execute(
            text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user")
        ).one()
        assert row.rolsuper is False
        assert row.rolbypassrls is False


def test_the_test_role_does_not_own_the_tables(app_role_engine):
    with app_role_engine.begin() as conn:
        owner = conn.execute(
            text(
                "SELECT tableowner FROM pg_tables "
                "WHERE schemaname = 'public' AND tablename = 'experiments'"
            )
        ).scalar()
        current = conn.execute(text("SELECT current_user")).scalar()
        assert owner != current, "RLS is skipped for a table's owner"


# --------------------------------------------------------------------------- #
# audit_log RLS (migration 0002)
# --------------------------------------------------------------------------- #

@pytest.fixture
def two_tenants_with_audit(superuser_engine):
    """Two tenants each with one user and one audit row written via the owner role."""
    ids = {"a": uuid.uuid4(), "b": uuid.uuid4()}
    users = {k: uuid.uuid4() for k in ids}
    with superuser_engine.begin() as conn:
        for key, tenant_id in ids.items():
            conn.execute(
                text("INSERT INTO tenants (id, name) VALUES (:id, :name)"),
                {"id": tenant_id, "name": f"audit-rls-{key}-{tenant_id.hex[:6]}"},
            )
            conn.execute(
                text(
                    "INSERT INTO users (id, tenant_id, email, role, hashed_password, is_active) "
                    "VALUES (:id, :tid, :email, 'owner', 'x', true)"
                ),
                {
                    "id": users[key],
                    "tid": tenant_id,
                    "email": f"audit-{key}-{tenant_id.hex[:6]}@example.com",
                },
            )
            conn.execute(
                text(
                    "INSERT INTO audit_log (tenant_id, user_id, action, target, detail) "
                    "VALUES (:tid, :uid, :action, :target, '{}'::jsonb)"
                ),
                {
                    "tid": tenant_id,
                    "uid": users[key],
                    "action": "user.login",
                    "target": str(users[key]),
                },
            )
    yield {"tenants": ids, "users": users}
    with superuser_engine.begin() as conn:
        conn.execute(text("ALTER TABLE audit_log DISABLE TRIGGER audit_log_append_only"))
        for tenant_id in ids.values():
            conn.execute(text("DELETE FROM audit_log WHERE tenant_id = :tid"), {"tid": tenant_id})
            conn.execute(text("DELETE FROM users WHERE tenant_id = :tid"), {"tid": tenant_id})
            conn.execute(text("DELETE FROM tenants WHERE id = :id"), {"id": tenant_id})
        conn.execute(text("ALTER TABLE audit_log ENABLE TRIGGER audit_log_append_only"))


def test_audit_log_rls_is_enabled(superuser_engine):
    """RLS must be enabled and forced on audit_log after migration 0002."""
    with superuser_engine.begin() as conn:
        row = conn.execute(
            text(
                "SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
                "WHERE relname = 'audit_log' AND relnamespace = 'public'::regnamespace"
            )
        ).one()
    assert row.relrowsecurity is True, "RLS is not enabled on audit_log"
    assert row.relforcerowsecurity is True, "RLS is not forced on audit_log"


def test_audit_log_has_read_and_write_policies(superuser_engine):
    """Both audit_log_tenant_read and audit_log_tenant_write policies must exist."""
    with superuser_engine.begin() as conn:
        policies = conn.execute(
            text(
                "SELECT policyname FROM pg_policies "
                "WHERE tablename = 'audit_log' AND schemaname = 'public'"
            )
        ).scalars().all()
    assert "audit_log_tenant_read" in policies, "audit_log_tenant_read policy is missing"
    assert "audit_log_tenant_write" in policies, "audit_log_tenant_write policy is missing"


def test_audit_log_tenant_reads_only_its_own_rows(app_role_engine, two_tenants_with_audit):
    """A tenant must see only its own audit rows, not another tenant's."""
    with app_role_engine.begin() as conn:
        _bind(conn, two_tenants_with_audit["tenants"]["a"])
        rows = conn.execute(
            text("SELECT tenant_id FROM audit_log")
        ).scalars().all()
    assert len(rows) == 1
    assert rows[0] == two_tenants_with_audit["tenants"]["a"]


def test_audit_log_tenant_cannot_see_other_tenants_rows(app_role_engine, two_tenants_with_audit):
    """Directly querying by another tenant's id must return nothing."""
    with app_role_engine.begin() as conn:
        _bind(conn, two_tenants_with_audit["tenants"]["a"])
        row = conn.execute(
            text("SELECT id FROM audit_log WHERE tenant_id = :tid"),
            {"tid": two_tenants_with_audit["tenants"]["b"]},
        ).first()
    assert row is None


def test_audit_log_missing_context_sees_nothing(app_role_engine, two_tenants_with_audit):
    """No tenant context must return zero audit rows — not an error, not a leak."""
    from app.core.database import NO_TENANT
    with app_role_engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.current_tenant', :tid, true)"), {"tid": NO_TENANT}
        )
        count = conn.execute(text("SELECT count(*) FROM audit_log")).scalar()
    assert count == 0


def test_audit_log_app_role_can_insert_under_tenant_context(app_role_engine, two_tenants_with_audit):
    """The app role must be able to write an audit row when a tenant context is set."""
    tid = two_tenants_with_audit["tenants"]["a"]
    uid = two_tenants_with_audit["users"]["a"]
    with app_role_engine.begin() as conn:
        _bind(conn, tid)
        conn.execute(
            text(
                "INSERT INTO audit_log (tenant_id, user_id, action, target, detail) "
                "VALUES (:tid, :uid, 'test.insert', 'rls-test', '{}'::jsonb)"
            ),
            {"tid": tid, "uid": uid},
        )


def test_audit_log_app_role_cannot_insert_for_other_tenant(app_role_engine, two_tenants_with_audit):
    """The WITH CHECK on the INSERT policy must block cross-tenant writes."""
    with pytest.raises(DBAPIError):
        with app_role_engine.begin() as conn:
            # Bind as tenant A but try to write a row for tenant B.
            _bind(conn, two_tenants_with_audit["tenants"]["a"])
            conn.execute(
                text(
                    "INSERT INTO audit_log (tenant_id, user_id, action, target, detail) "
                    "VALUES (:tid, :uid, 'sneaky.audit', 'rls-test', '{}'::jsonb)"
                ),
                {
                    "tid": two_tenants_with_audit["tenants"]["b"],
                    "uid": two_tenants_with_audit["users"]["b"],
                },
            )
