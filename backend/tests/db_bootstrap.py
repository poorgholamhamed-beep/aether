"""Applies the Row Level Security policies and triggers to a freshly created schema.

``Base.metadata.create_all`` builds tables but knows nothing about policies, so the
integration tests would be meaningless without this. It mirrors the migration;
the migration remains the source of truth for production.
"""

from __future__ import annotations

from sqlalchemy import Engine, text

TENANT_SCOPED = (
    "users",
    "conversations",
    "messages",
    "code_artifacts",
    "experiments",
    "jobs",
    "decisions",
    "evidence_records",
    "policies",
)

_IMMUTABLE_FUNCTION = """
CREATE OR REPLACE FUNCTION evidence_records_immutable() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF OLD.status = 'FINALIZED' THEN
            RAISE EXCEPTION 'evidence record % is finalized and cannot be deleted', OLD.id;
        END IF;
        RETURN OLD;
    END IF;
    IF OLD.status = 'FINALIZED' THEN
        RAISE EXCEPTION 'evidence record % is finalized and cannot be modified', OLD.id;
    END IF;
    IF NEW.status = 'FINALIZED' THEN
        IF NEW.content_hash IS NULL OR NEW.manifest_hash IS NULL THEN
            RAISE EXCEPTION 'a finalized evidence record must carry both hashes';
        END IF;
        NEW.finalized_at := COALESCE(NEW.finalized_at, now());
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql
"""

_REJECT_MUTATION_FUNCTION = """
CREATE OR REPLACE FUNCTION reject_mutation() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION '% rows are append-only', TG_TABLE_NAME;
END;
$$ LANGUAGE plpgsql
"""


def apply_policies(engine: Engine) -> None:
    with engine.begin() as conn:
        for table in TENANT_SCOPED:
            conn.execute(text(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY"))
            conn.execute(text(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY"))
            conn.execute(text(f"DROP POLICY IF EXISTS {table}_tenant_isolation ON {table}"))
            conn.execute(
                text(
                    f"""
                    CREATE POLICY {table}_tenant_isolation ON {table}
                    USING (tenant_id = current_setting('app.current_tenant', true)::uuid)
                    WITH CHECK (tenant_id = current_setting('app.current_tenant', true)::uuid)
                    """
                )
            )

        # users: allow the very first row of a brand-new tenant (registration).
        conn.execute(text("DROP POLICY IF EXISTS users_tenant_isolation ON users"))
        conn.execute(
            text(
                """
                CREATE POLICY users_tenant_isolation ON users
                USING (tenant_id = current_setting('app.current_tenant', true)::uuid)
                WITH CHECK (
                    tenant_id = current_setting('app.current_tenant', true)::uuid
                    OR NOT EXISTS (SELECT 1 FROM users u2 WHERE u2.tenant_id = users.tenant_id)
                )
                """
            )
        )

        conn.execute(text(_IMMUTABLE_FUNCTION))
        conn.execute(
            text(
                "DROP TRIGGER IF EXISTS evidence_records_immutable_trigger ON evidence_records"
            )
        )
        conn.execute(
            text(
                """
                CREATE TRIGGER evidence_records_immutable_trigger
                BEFORE UPDATE OR DELETE ON evidence_records
                FOR EACH ROW EXECUTE FUNCTION evidence_records_immutable()
                """
            )
        )

        conn.execute(text(_REJECT_MUTATION_FUNCTION))
        for table in ("decisions", "audit_log"):
            conn.execute(text(f"DROP TRIGGER IF EXISTS {table}_append_only ON {table}"))
            conn.execute(
                text(
                    f"""
                    CREATE TRIGGER {table}_append_only
                    BEFORE UPDATE OR DELETE ON {table}
                    FOR EACH ROW EXECUTE FUNCTION reject_mutation()
                    """
                )
            )


# --------------------------------------------------------------------------- #
# Constraints that the migration declares inline
# --------------------------------------------------------------------------- #
# ``Base.metadata.create_all`` only emits CHECK constraints that SQLAlchemy can
# express portably; these are added explicitly so the integration tests exercise
# the same guards production has.

_CHECKS: tuple[tuple[str, str, str], ...] = (
    ("jobs", "ck_jobs_type", "type in ('classical','quantum')"),
    (
        "jobs",
        "ck_jobs_status",
        "status in ('QUEUED','RUNNING','SUCCEEDED','FAILED','CANCELLED')",
    ),
    (
        "jobs",
        "ck_jobs_quantum_requires_approval",
        "type <> 'quantum' OR approval_decision_id IS NOT NULL",
    ),
    (
        "experiments",
        "ck_experiments_status",
        "status in ('DRAFT','SUBMITTED','BASELINE_RUNNING','BASELINE_DONE','DECIDED',"
        "'QUANTUM_RUNNING','COMPARED','FINALIZED','FAILED')",
    ),
    (
        "decisions",
        "ck_decisions_outcome",
        "outcome in ('APPROVED','REJECTED','INCONCLUSIVE')",
    ),
    ("evidence_records", "ck_evidence_status", "status in ('DRAFT','FINALIZED')"),
    ("users", "ck_users_role", "role in ('owner','admin','researcher','viewer')"),
)


def apply_constraints(engine: Engine) -> None:
    with engine.begin() as conn:
        for table, name, expression in _CHECKS:
            conn.execute(text(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name}"))
            conn.execute(
                text(f"ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({expression})")
            )
