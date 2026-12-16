"""Add a fail-closed tenant-level external LLM consent flag.

Revision ID: 0007_tenant_llm_consent
Revises: 0006_scientific_pilot
"""
from alembic import op
import sqlalchemy as sa

revision = "0007_tenant_llm_consent"
down_revision = "0006_scientific_pilot"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "tenants",
        sa.Column(
            "llm_provider_consent",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    op.drop_column("tenants", "llm_provider_consent")
