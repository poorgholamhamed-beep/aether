"""durable, tenant-scoped QAOA optimizer event stream

Revision ID: 0004_optimizer_run_events
Revises: 0003_auth_user_lookup
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0004_optimizer_run_events"
down_revision = "0003_auth_user_lookup"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "optimizer_run_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("job_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("experiment_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("event_key", sa.String(length=128), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("sequence >= 1", name="ck_optimizer_event_sequence"),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"]),
        sa.ForeignKeyConstraint(["experiment_id"], ["experiments.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("job_id", "event_key", name="uq_optimizer_event_job_key"),
        sa.UniqueConstraint("job_id", "sequence", name="uq_optimizer_event_job_sequence"),
    )
    op.create_index("ix_optimizer_event_job_sequence", "optimizer_run_events", ["job_id", "sequence"])
    op.execute("ALTER TABLE optimizer_run_events ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE optimizer_run_events FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY optimizer_run_events_tenant_isolation ON optimizer_run_events
        USING (tenant_id = current_setting('app.current_tenant', true)::uuid)
        WITH CHECK (tenant_id = current_setting('app.current_tenant', true)::uuid)
    """)
    # Explicit grants also cover environments where default privileges were not
    # configured for the migration owner; aether_app remains subject to RLS.
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aether_app') THEN
                EXECUTE 'GRANT SELECT, INSERT ON optimizer_run_events TO aether_app';
            END IF;
        END $$
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION reject_optimizer_event_mutation() RETURNS trigger AS $$
        BEGIN RAISE EXCEPTION 'optimizer_run_events rows are append-only'; END;
        $$ LANGUAGE plpgsql
    """)
    op.execute("""
        CREATE TRIGGER optimizer_run_events_append_only
        BEFORE UPDATE OR DELETE ON optimizer_run_events
        FOR EACH ROW EXECUTE FUNCTION reject_optimizer_event_mutation()
    """)
    # Append-only at both trigger and app-role privilege layers.


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS reject_optimizer_event_mutation() CASCADE")
    op.drop_table("optimizer_run_events")
