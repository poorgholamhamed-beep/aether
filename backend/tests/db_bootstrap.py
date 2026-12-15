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
    "optimizer_run_events",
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


_TENANT_HAS_USERS = """
CREATE OR REPLACE FUNCTION tenant_has_users(p_tenant uuid) RETURNS boolean
LANGUAGE sql SECURITY DEFINER STABLE SET search_path = public AS $$
    SELECT EXISTS (SELECT 1 FROM users WHERE tenant_id = p_tenant)
$$
"""


# Scoped login lookup (migration 0003). Login runs before a tenant is known,
# so an ordinary SELECT on users is hidden by RLS. The function is the only
# read path the app role gets, and it accepts one exact email only.
_AUTH_LOOKUP_FUNCTION = """
CREATE OR REPLACE FUNCTION auth_lookup_user_candidates(p_email text)
RETURNS TABLE (
    id uuid,
    tenant_id uuid,
    role text,
    hashed_password text,
    is_active boolean
)
LANGUAGE sql
SECURITY DEFINER
STABLE
SET search_path = pg_catalog, public
AS $$
    SELECT u.id, u.tenant_id, u.role::text, u.hashed_password, u.is_active
    FROM public.users AS u
    WHERE lower(u.email) = lower(p_email)
$$
"""


# audit_log RLS policies (migration 0002).
# SELECT: a tenant reads only its own rows.
# INSERT: the app role writes rows inside a tenant context (login, register).
# No UPDATE or DELETE policy: the append-only trigger already blocks those;
# the absence of a permissive policy is an extra defence layer.
_AUDIT_LOG_POLICIES = """
ALTER TABLE audit_log ENABLE ROW LEVEL SECURITY;
ALTER TABLE audit_log FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS audit_log_tenant_read ON audit_log;
CREATE POLICY audit_log_tenant_read ON audit_log FOR SELECT
    USING (tenant_id = current_setting('app.current_tenant', true)::uuid);
DROP POLICY IF EXISTS audit_log_tenant_write ON audit_log;
CREATE POLICY audit_log_tenant_write ON audit_log FOR INSERT
    WITH CHECK (tenant_id = current_setting('app.current_tenant', true)::uuid);
"""


def apply_policies(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(text(_TENANT_HAS_USERS))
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
                    -- A SECURITY DEFINER function: a subquery on `users` inside a
                    -- policy on `users` recurses infinitely.
                    OR NOT tenant_has_users(tenant_id)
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
                BEFORE INSERT OR UPDATE OR DELETE ON evidence_records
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
        # audit_log RLS read + write policies (mirrors migration 0002).
        for statement in filter(None, (s.strip() for s in _AUDIT_LOG_POLICIES.split(";"))):
            conn.execute(text(statement))

        # optimizer_run_events append-only trigger (mirrors migration 0004).
        # Uses its own function so the error message names the table explicitly.
        conn.execute(text(
            """
            CREATE OR REPLACE FUNCTION reject_optimizer_event_mutation()
            RETURNS trigger AS $$
            BEGIN
                RAISE EXCEPTION 'optimizer_run_events rows are append-only';
            END;
            $$ LANGUAGE plpgsql
            """
        ))
        conn.execute(text(
            "DROP TRIGGER IF EXISTS optimizer_run_events_append_only ON optimizer_run_events"
        ))
        conn.execute(text(
            """
            CREATE TRIGGER optimizer_run_events_append_only
            BEFORE UPDATE OR DELETE ON optimizer_run_events
            FOR EACH ROW EXECUTE FUNCTION reject_optimizer_event_mutation()
            """
        ))

        # Scoped login lookup (mirrors migration 0003). Test app roles receive
        # EXECUTE explicitly in their fixtures, as aether_app does in production.
        conn.execute(text(_AUTH_LOOKUP_FUNCTION))
        conn.execute(
            text("REVOKE ALL ON FUNCTION auth_lookup_user_candidates(text) FROM PUBLIC")
        )


# --------------------------------------------------------------------------- #
# Constraints the migration declares inline
# --------------------------------------------------------------------------- #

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
    ("decisions", "ck_decisions_outcome", "outcome in ('APPROVED','REJECTED','INCONCLUSIVE')"),
    ("evidence_records", "ck_evidence_status", "status in ('DRAFT','FINALIZED')"),
    ("users", "ck_users_role", "role in ('owner','admin','researcher','viewer')"),
    ("optimizer_run_events", "ck_optimizer_event_sequence", "sequence >= 1"),
)


def apply_constraints(engine: Engine) -> None:
    with engine.begin() as conn:
        for table, name, expression in _CHECKS:
            conn.execute(text(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name}"))
            conn.execute(
                text(f"ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({expression})")
            )


# --------------------------------------------------------------------------- #
# documentation_chunks: pgvector column and index
# --------------------------------------------------------------------------- #
# Declared outside the ORM models so the application has no hard dependency on the
# vector type being importable at model-import time.

_DOCUMENTATION_TABLE = """
CREATE TABLE IF NOT EXISTS documentation_chunks (
    id BIGSERIAL PRIMARY KEY,
    tenant_id UUID REFERENCES tenants(id) ON DELETE CASCADE,
    source VARCHAR(300) NOT NULL,
    version VARCHAR(64) NOT NULL,
    ordinal INTEGER NOT NULL DEFAULT 0,
    content TEXT NOT NULL,
    embedding vector(384),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""


def try_enable_vector(engine: Engine) -> bool:
    """Best-effort ``CREATE EXTENSION vector``; False when unavailable."""
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        return True
    except Exception:
        return False


_DOCUMENTATION_POLICIES = """
ALTER TABLE documentation_chunks ENABLE ROW LEVEL SECURITY;
ALTER TABLE documentation_chunks FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS documentation_chunks_read ON documentation_chunks;
CREATE POLICY documentation_chunks_read ON documentation_chunks FOR SELECT
    USING (
        tenant_id IS NULL
        OR tenant_id = current_setting('app.current_tenant', true)::uuid
    );
DROP POLICY IF EXISTS documentation_chunks_write ON documentation_chunks;
CREATE POLICY documentation_chunks_write ON documentation_chunks FOR INSERT
    WITH CHECK (
        tenant_id IS NULL
        OR tenant_id = current_setting('app.current_tenant', true)::uuid
    );
"""


def apply_documentation_policies(conn) -> None:
    """RLS on the RAG table, whichever column type it ended up with.

    A database without pgvector still gets a `documentation_chunks` table, and a
    table holding per-tenant rows with RLS switched off is the exact leak the
    isolation tests exist to catch. The policies therefore belong to the table,
    not to the extension.

    It takes the caller's connection on purpose: opening its own would wait
    forever for the lock the caller's transaction holds on this table.
    """
    for statement in filter(None, (s.strip() for s in _DOCUMENTATION_POLICIES.split(";"))):
        conn.execute(text(statement))


def apply_vector_schema(engine: Engine) -> None:
    """Create the RAG table. Degrades to TEXT when pgvector is not installed.

    The decision and evidence paths never touch this table, so a database without
    pgvector must still be able to run the whole suite.
    """
    has_vector = try_enable_vector(engine)
    with engine.begin() as conn:
        if not has_vector:
            conn.execute(text("DROP TABLE IF EXISTS documentation_chunks"))
            conn.execute(
                text(
                    """
                    CREATE TABLE documentation_chunks (
                        id BIGSERIAL PRIMARY KEY,
                        tenant_id UUID REFERENCES tenants(id) ON DELETE CASCADE,
                        source VARCHAR(300) NOT NULL,
                        version VARCHAR(64) NOT NULL,
                        ordinal INTEGER NOT NULL DEFAULT 0,
                        content TEXT NOT NULL,
                        embedding TEXT,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                    )
                    """
                )
            )
            # The policies go inside this same transaction. Handing them to a
            # second connection deadlocks: that connection waits for the lock
            # this one holds on the table it is still creating.
            apply_documentation_policies(conn)
            return
        conn.execute(text("DROP TABLE IF EXISTS documentation_chunks"))
        conn.execute(text(_DOCUMENTATION_TABLE))
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_documentation_source_version "
                "ON documentation_chunks (source, version)"
            )
        )
        conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_documentation_tenant ON documentation_chunks (tenant_id)")
        )
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_documentation_embedding "
                "ON documentation_chunks USING hnsw (embedding vector_cosine_ops)"
            )
        )
        conn.execute(text("ALTER TABLE documentation_chunks ENABLE ROW LEVEL SECURITY"))
        conn.execute(text("ALTER TABLE documentation_chunks FORCE ROW LEVEL SECURITY"))
        conn.execute(
            text("DROP POLICY IF EXISTS documentation_chunks_read ON documentation_chunks")
        )
        conn.execute(
            text(
                """
                CREATE POLICY documentation_chunks_read ON documentation_chunks FOR SELECT
                USING (
                    tenant_id IS NULL
                    OR tenant_id = current_setting('app.current_tenant', true)::uuid
                )
                """
            )
        )
        conn.execute(
            text("DROP POLICY IF EXISTS documentation_chunks_write ON documentation_chunks")
        )
        conn.execute(
            text(
                """
                CREATE POLICY documentation_chunks_write ON documentation_chunks FOR INSERT
                WITH CHECK (
                    tenant_id IS NULL
                    OR tenant_id = current_setting('app.current_tenant', true)::uuid
                )
                """
            )
        )
