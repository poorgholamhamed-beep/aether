"""P2 tenant integrity, submission uniqueness, and refresh-token rotation.

Revision ID: 0005_p2_integrity
Revises: 0004_optimizer_run_events
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
revision = "0005_p2_integrity"
down_revision = "0004_optimizer_run_events"
branch_labels = None
depends_on = None

def upgrade():
    # Composite tenant-scoped references. Existing rows are validated by PostgreSQL.
    op.create_unique_constraint("uq_users_tenant_id", "users", ["tenant_id", "id"])
    op.create_unique_constraint("uq_experiments_tenant_id", "experiments", ["tenant_id", "id"])
    op.create_unique_constraint("uq_decisions_tenant_experiment_id", "decisions", ["tenant_id", "experiment_id", "id"])
    op.create_unique_constraint("uq_jobs_tenant_experiment_id", "jobs", ["tenant_id", "experiment_id", "id"])
    op.create_unique_constraint("uq_jobs_tenant_id", "jobs", ["tenant_id", "id"])
    op.create_unique_constraint("uq_decisions_tenant_id", "decisions", ["tenant_id", "id"])
    op.create_unique_constraint("uq_decisions_experiment", "decisions", ["experiment_id"])
    op.create_unique_constraint("uq_jobs_experiment_type", "jobs", ["experiment_id", "type"])
    op.create_foreign_key("fk_experiments_tenant_owner", "experiments", "users", ["tenant_id", "user_id"], ["tenant_id", "id"], ondelete="CASCADE")
    for table in ("decisions", "jobs", "evidence_records"):
        op.create_foreign_key(f"fk_{table}_tenant_experiment", table, "experiments", ["tenant_id", "experiment_id"], ["tenant_id", "id"], ondelete="CASCADE")
    op.create_foreign_key("fk_jobs_tenant_approval", "jobs", "decisions", ["tenant_id", "experiment_id", "approval_decision_id"], ["tenant_id", "experiment_id", "id"])
    op.create_foreign_key("fk_optimizer_event_tenant_experiment", "optimizer_run_events", "experiments", ["tenant_id", "experiment_id"], ["tenant_id", "id"])
    op.create_foreign_key("fk_optimizer_event_tenant_job", "optimizer_run_events", "jobs", ["tenant_id", "experiment_id", "job_id"], ["tenant_id", "experiment_id", "id"])
    op.create_table("refresh_sessions",
        sa.Column("token_hash", sa.String(64), primary_key=True),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(["tenant_id", "user_id"], ["users.tenant_id", "users.id"], ondelete="CASCADE", name="fk_refresh_sessions_tenant_user"),
    )
    op.create_index("ix_refresh_sessions_tenant_user", "refresh_sessions", ["tenant_id", "user_id"])
    op.execute("ALTER TABLE refresh_sessions ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE refresh_sessions FORCE ROW LEVEL SECURITY")
    op.execute("CREATE POLICY refresh_sessions_tenant_isolation ON refresh_sessions USING (tenant_id = current_setting('app.current_tenant', true)::uuid) WITH CHECK (tenant_id = current_setting('app.current_tenant', true)::uuid)")
    op.execute("DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='aether_app') THEN GRANT SELECT, INSERT, UPDATE, DELETE ON refresh_sessions TO aether_app; END IF; END $$")

def downgrade():
    for table, name in [("optimizer_run_events","fk_optimizer_event_tenant_job"),("optimizer_run_events","fk_optimizer_event_tenant_experiment"),("jobs","fk_jobs_tenant_approval"),("evidence_records","fk_evidence_records_tenant_experiment"),("jobs","fk_jobs_tenant_experiment"),("decisions","fk_decisions_tenant_experiment"),("experiments","fk_experiments_tenant_owner"),("refresh_sessions","fk_refresh_sessions_tenant_user")]:
        op.drop_constraint(name, table, type_="foreignkey")
    op.drop_table("refresh_sessions")
    for table, name in [("jobs","uq_jobs_experiment_type"),("decisions","uq_decisions_experiment"),("jobs","uq_jobs_tenant_experiment_id"),("decisions","uq_decisions_tenant_experiment_id"),("experiments","uq_experiments_tenant_id"),("users","uq_users_tenant_id"),("jobs","uq_jobs_tenant_id"),("decisions","uq_decisions_tenant_id")]:
        op.drop_constraint(name, table, type_="unique")
