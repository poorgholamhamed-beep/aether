"""initial schema, row level security, immutability triggers

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-13

Three things in this migration are load-bearing and must not be edited casually:

1. **Row Level Security** on every tenant-scoped table, comparing each row's
   ``tenant_id`` against ``current_setting('app.current_tenant')``. Missing or
   empty context denies everything rather than defaulting to open.
2. **Immutability** of finalized evidence records: a trigger rejects UPDATE and
   DELETE once ``status = 'FINALIZED'``.
3. **The quantum-job guard**: a CHECK constraint refuses a ``jobs`` row of type
   ``quantum`` that does not reference an approving decision.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None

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


def _vector_available() -> bool:
    """pgvector is optional for the MVP: nothing in the decision or evidence path
    uses it. When it is missing, the RAG table falls back to a TEXT column so the
    schema still builds; embeddings then live outside the database until the
    extension is installed."""
    bind = op.get_bind()
    row = bind.execute(
        sa.text("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'")
    ).first()
    if row is None:
        return False
    try:
        bind.execute(sa.text("CREATE EXTENSION IF NOT EXISTS vector"))
        return True
    except Exception:
        return False


def upgrade() -> None:
    has_vector = _vector_available()

    # ------------------------------------------------------------------ #
    # tenants
    # ------------------------------------------------------------------ #
    op.create_table(
        "tenants",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String(200), nullable=False, unique=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )

    # ------------------------------------------------------------------ #
    # users
    # ------------------------------------------------------------------ #
    op.create_table(
        "users",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("email", sa.String(320), nullable=False),
        sa.Column("role", sa.String(32), nullable=False, server_default="researcher"),
        sa.Column("hashed_password", sa.String(255), nullable=False),
        sa.Column("is_active", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("tenant_id", "email", name="uq_users_tenant_email"),
        sa.CheckConstraint(
            "role in ('owner','admin','researcher','viewer')", name="ck_users_role"
        ),
    )
    op.create_index("ix_users_tenant", "users", ["tenant_id"])

    # ------------------------------------------------------------------ #
    # conversations / messages / code artifacts
    # ------------------------------------------------------------------ #
    op.create_table(
        "conversations",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("title", sa.String(300), nullable=False, server_default="Untitled"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.create_index(
        "ix_conversations_tenant_created", "conversations", ["tenant_id", "created_at"]
    )

    op.create_table(
        "messages",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "conversation_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("content", sa.Text, nullable=False),
        sa.Column(
            "meta", postgresql.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "role in ('user','assistant','system','tool')", name="ck_messages_role"
        ),
    )
    op.create_index(
        "ix_messages_conversation_created", "messages", ["conversation_id", "created_at"]
    )

    op.create_table(
        "code_artifacts",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "conversation_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("source", sa.Text, nullable=False),
        sa.Column("language", sa.String(32), nullable=False, server_default="python"),
        sa.Column(
            "validation_status", sa.String(32), nullable=False, server_default="unvalidated"
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("conversation_id", "version", name="uq_code_artifacts_version"),
    )
    op.create_index("ix_code_artifacts_tenant", "code_artifacts", ["tenant_id"])

    # ------------------------------------------------------------------ #
    # experiments
    # ------------------------------------------------------------------ #
    op.create_table(
        "experiments",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.String(300), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="DRAFT"),
        sa.Column(
            "specification",
            postgresql.JSONB,
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "status in ('DRAFT','SUBMITTED','BASELINE_RUNNING','BASELINE_DONE','DECIDED',"
            "'QUANTUM_RUNNING','COMPARED','FINALIZED','FAILED')",
            name="ck_experiments_status",
        ),
    )
    op.create_index("ix_experiments_tenant_status", "experiments", ["tenant_id", "status"])
    op.create_index("ix_experiments_tenant_created", "experiments", ["tenant_id", "created_at"])

    # ------------------------------------------------------------------ #
    # decisions (before jobs: jobs reference a decision)
    # ------------------------------------------------------------------ #
    op.create_table(
        "decisions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "experiment_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("experiments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column(
            "reason_codes", postgresql.JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        sa.Column(
            "findings", postgresql.JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        sa.Column("policy_version", sa.String(32), nullable=False),
        sa.Column("confidence", sa.Float),
        sa.Column(
            "detail", postgresql.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "outcome in ('APPROVED','REJECTED','INCONCLUSIVE')", name="ck_decisions_outcome"
        ),
    )
    op.create_index("ix_decisions_experiment", "decisions", ["experiment_id"])

    # ------------------------------------------------------------------ #
    # jobs
    # ------------------------------------------------------------------ #
    op.create_table(
        "jobs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "experiment_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("experiments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("type", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="QUEUED"),
        sa.Column("rq_job_id", sa.String(128)),
        sa.Column(
            "configuration",
            postgresql.JSONB,
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("result", postgresql.JSONB),
        sa.Column("error", sa.Text),
        sa.Column(
            "approval_decision_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("decisions.id", ondelete="RESTRICT"),
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("type in ('classical','quantum')", name="ck_jobs_type"),
        sa.CheckConstraint(
            "status in ('QUEUED','RUNNING','SUCCEEDED','FAILED','CANCELLED')",
            name="ck_jobs_status",
        ),
        sa.CheckConstraint(
            "type <> 'quantum' OR approval_decision_id IS NOT NULL",
            name="ck_jobs_quantum_requires_approval",
        ),
    )
    op.create_index("ix_jobs_experiment_type", "jobs", ["experiment_id", "type"])
    op.create_index("ix_jobs_status", "jobs", ["status"])

    # ------------------------------------------------------------------ #
    # evidence_records
    # ------------------------------------------------------------------ #
    op.create_table(
        "evidence_records",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "experiment_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("experiments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("sequence", sa.Integer, nullable=False, server_default="1"),
        sa.Column("status", sa.String(16), nullable=False, server_default="DRAFT"),
        sa.Column("evidence_version", sa.String(16), nullable=False, server_default="1.0"),
        sa.Column("policy_version", sa.String(32), nullable=False),
        sa.Column("parent_hash", sa.String(80), nullable=False, server_default="genesis"),
        sa.Column("content_hash", sa.String(80)),
        sa.Column("manifest_hash", sa.String(80)),
        sa.Column(
            "manifest", postgresql.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("finalized_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("status in ('DRAFT','FINALIZED')", name="ck_evidence_status"),
        sa.UniqueConstraint("experiment_id", "sequence", name="uq_evidence_sequence"),
    )
    op.create_index("ix_evidence_experiment", "evidence_records", ["experiment_id", "sequence"])

    # ------------------------------------------------------------------ #
    # documentation_chunks (RAG)
    # ------------------------------------------------------------------ #
    embedding_type = "vector(384)" if has_vector else "TEXT"
    op.execute(
        f"""
        CREATE TABLE documentation_chunks (
            id BIGSERIAL PRIMARY KEY,
            tenant_id UUID REFERENCES tenants(id) ON DELETE CASCADE,
            source VARCHAR(300) NOT NULL,
            version VARCHAR(64) NOT NULL,
            ordinal INTEGER NOT NULL DEFAULT 0,
            content TEXT NOT NULL,
            embedding {embedding_type},
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_documentation_source_version ON documentation_chunks (source, version)"
    )
    op.execute("CREATE INDEX ix_documentation_tenant ON documentation_chunks (tenant_id)")
    if has_vector:
        op.execute(
            "CREATE INDEX ix_documentation_embedding ON documentation_chunks "
            "USING hnsw (embedding vector_cosine_ops)"
        )

    # ------------------------------------------------------------------ #
    # policies
    # ------------------------------------------------------------------ #
    op.create_table(
        "policies",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("code", sa.String(64), nullable=False),
        sa.Column(
            "value", postgresql.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column("is_hard", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("tenant_id", "code", name="uq_policies_tenant_code"),
    )
    op.create_index("ix_policies_tenant", "policies", ["tenant_id"])

    # ------------------------------------------------------------------ #
    # audit_log (append-only, no RLS write path for the app role)
    # ------------------------------------------------------------------ #
    op.create_table(
        "audit_log",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True)),
        sa.Column("user_id", postgresql.UUID(as_uuid=True)),
        sa.Column("action", sa.String(120), nullable=False),
        sa.Column("target", sa.String(200)),
        sa.Column(
            "detail", postgresql.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.create_index("ix_audit_tenant_created", "audit_log", ["tenant_id", "created_at"])

    # ================================================================== #
    # Row Level Security
    # ================================================================== #
    # current_setting(..., true) returns NULL when unset, and `tenant_id =
    # NULL` is NULL (not true), so a missing context denies every row.
    for table in TENANT_SCOPED:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"""
            CREATE POLICY {table}_tenant_isolation ON {table}
            USING (tenant_id = current_setting('app.current_tenant', true)::uuid)
            WITH CHECK (tenant_id = current_setting('app.current_tenant', true)::uuid)
            """
        )

    # audit_log has a tenant_id but no read policy on purpose: nothing returns
    # audit rows to a tenant in the MVP, and enabling RLS without a policy would
    # hide the rows from the service layer that writes them. It is append-only by
    # trigger, so a tenant cannot alter another tenant's trail. A read policy is
    # owed before any endpoint exposes audit rows — see docs/LIMITATIONS.md.

    # users: registration inserts the first row of a brand-new tenant, so the
    # write policy also allows rows whose tenant has no other users yet.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION tenant_has_users(p_tenant uuid) RETURNS boolean
        LANGUAGE sql SECURITY DEFINER STABLE SET search_path = public AS $$
            SELECT EXISTS (SELECT 1 FROM users WHERE tenant_id = p_tenant)
        $$
        """
    )
    op.execute("DROP POLICY users_tenant_isolation ON users")
    op.execute(
        """
        CREATE POLICY users_tenant_isolation ON users
        USING (tenant_id = current_setting('app.current_tenant', true)::uuid)
        WITH CHECK (
            tenant_id = current_setting('app.current_tenant', true)::uuid
            -- SECURITY DEFINER: a subquery on `users` inside a policy on `users`
            -- recurses infinitely ("infinite recursion detected in policy").
            OR NOT tenant_has_users(tenant_id)
        )
        """
    )

    # The shared documentation corpus (tenant_id IS NULL) is readable by everyone;
    # tenant-owned chunks stay isolated.
    op.execute("ALTER TABLE documentation_chunks ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE documentation_chunks FORCE ROW LEVEL SECURITY")
    op.execute(
        """
        CREATE POLICY documentation_chunks_read ON documentation_chunks FOR SELECT
        USING (
            tenant_id IS NULL
            OR tenant_id = current_setting('app.current_tenant', true)::uuid
        )
        """
    )
    op.execute(
        """
        CREATE POLICY documentation_chunks_write ON documentation_chunks FOR INSERT
        WITH CHECK (
            tenant_id IS NULL
            OR tenant_id = current_setting('app.current_tenant', true)::uuid
        )
        """
    )

    # ================================================================== #
    # Immutability of finalized evidence
    # ================================================================== #
    op.execute(
        """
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
    )
    op.execute(
        """
        CREATE TRIGGER evidence_records_immutable_trigger
        BEFORE INSERT OR UPDATE OR DELETE ON evidence_records
        FOR EACH ROW EXECUTE FUNCTION evidence_records_immutable()
        """
    )

    # Decisions and audit rows are append-only too.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION reject_mutation() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION '% rows are append-only', TG_TABLE_NAME;
        END;
        $$ LANGUAGE plpgsql
        """
    )
    for table in ("decisions", "audit_log"):
        op.execute(
            f"""
            CREATE TRIGGER {table}_append_only
            BEFORE UPDATE OR DELETE ON {table}
            FOR EACH ROW EXECUTE FUNCTION reject_mutation()
            """
        )


def downgrade() -> None:
    for table in ("decisions", "audit_log"):
        op.execute(f"DROP TRIGGER IF EXISTS {table}_append_only ON {table}")
    op.execute("DROP TRIGGER IF EXISTS evidence_records_immutable_trigger ON evidence_records")
    op.execute("DROP FUNCTION IF EXISTS reject_mutation()")
    op.execute("DROP FUNCTION IF EXISTS evidence_records_immutable()")

    op.drop_table("audit_log")
    op.drop_table("policies")
    op.execute("DROP TABLE IF EXISTS documentation_chunks")
    op.drop_table("evidence_records")
    op.drop_table("jobs")
    op.drop_table("decisions")
    op.drop_table("experiments")
    op.drop_table("code_artifacts")
    op.drop_table("messages")
    op.drop_table("conversations")
    op.drop_table("users")
    op.drop_table("tenants")
