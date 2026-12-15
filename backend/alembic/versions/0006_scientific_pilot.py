"""Add opt-in bounded scientific pilot records.

Revision ID: 0006_scientific_pilot
Revises: 0005_p2_integrity
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
revision = "0006_scientific_pilot"
down_revision = "0005_p2_integrity"
branch_labels = None
depends_on = None

def upgrade():
    op.create_table("scientific_pilots",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("experiment_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("request_hash", sa.String(80), nullable=False),
        sa.Column("result", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("experiment_id", "request_hash", name="uq_scientific_pilot_request"),
        sa.ForeignKeyConstraint(["tenant_id", "experiment_id"], ["experiments.tenant_id", "experiments.id"], ondelete="CASCADE", name="fk_scientific_pilots_tenant_experiment"),
    )
    op.create_index("ix_scientific_pilots_experiment", "scientific_pilots", ["experiment_id"])
    op.execute("ALTER TABLE scientific_pilots ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE scientific_pilots FORCE ROW LEVEL SECURITY")
    op.execute("CREATE POLICY scientific_pilots_tenant_isolation ON scientific_pilots USING (tenant_id = current_setting('app.current_tenant', true)::uuid) WITH CHECK (tenant_id = current_setting('app.current_tenant', true)::uuid)")
    op.execute("DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='aether_app') THEN GRANT SELECT, INSERT ON scientific_pilots TO aether_app; END IF; END $$")

def downgrade():
    op.drop_table("scientific_pilots")
