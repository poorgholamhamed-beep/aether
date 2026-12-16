"""Track the immutable encoder and source-content fingerprint for RAG vectors.

Revision ID: 0008_document_embedding_provenance
Revises: 0007_tenant_llm_consent
"""
from alembic import op
import sqlalchemy as sa

revision = "0008_document_embedding_provenance"
down_revision = "0007_tenant_llm_consent"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "documentation_chunks",
        sa.Column("embedding_model", sa.String(length=200), nullable=True),
    )
    op.add_column(
        "documentation_chunks",
        sa.Column("embedding_revision", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "documentation_chunks",
        sa.Column("embedding_content_sha256", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "documentation_chunks",
        sa.Column("embedding_content_md5", sa.String(length=32), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("documentation_chunks", "embedding_content_md5")
    op.drop_column("documentation_chunks", "embedding_content_sha256")
    op.drop_column("documentation_chunks", "embedding_revision")
    op.drop_column("documentation_chunks", "embedding_model")
