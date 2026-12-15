"""audit_log RLS read policy

Revision ID: 0002_audit_log_rls
Revises: 0001_initial
Create Date: 2026-12-15

audit_log has carried a tenant_id since the initial migration but had no RLS
policy. This was a deliberate deferral: enabling RLS without a read policy would
hide rows from the service layer that writes them (the app role), breaking login
and registration auditing. The gap was documented in docs/LIMITATIONS.md §4.

This migration closes the gap:
  - Enables RLS and FORCE ROW LEVEL SECURITY on audit_log.
  - Adds a SELECT policy so a tenant can read its own rows.
  - Adds an INSERT policy so the app role can still write rows under tenant context.
  - Does NOT add UPDATE or DELETE policies: the append-only trigger already blocks
    those at the trigger level; the absence of a permissive policy is an
    extra layer of defence.

The app role (aether_app) must already exist. If it does not (fresh dev setup
without the full infra/init SQL) the migration still applies: the GRANT runs
only when the role exists.
"""
from __future__ import annotations

from alembic import op


revision = "0002_audit_log_rls"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Enable RLS. FORCE ensures it applies to the table owner too.
    op.execute("ALTER TABLE audit_log ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE audit_log FORCE ROW LEVEL SECURITY")

    # SELECT: a tenant sees only its own audit rows.
    # current_setting(..., true) returns NULL when unset; NULL = uuid is NULL
    # (not TRUE), so a missing context returns no rows — same behaviour as every
    # other tenant-scoped table.
    op.execute(
        """
        CREATE POLICY audit_log_tenant_read ON audit_log FOR SELECT
        USING (tenant_id = current_setting('app.current_tenant', true)::uuid)
        """
    )

    # INSERT: the app role writes audit rows inside a tenant context (login,
    # register). Without an INSERT policy the write would be blocked by FORCE RLS
    # once RLS is enabled, breaking auth.
    op.execute(
        """
        CREATE POLICY audit_log_tenant_write ON audit_log FOR INSERT
        WITH CHECK (tenant_id = current_setting('app.current_tenant', true)::uuid)
        """
    )

    # Grant the app role INSERT on audit_log if it exists (production setup).
    # This is idempotent: IF EXISTS prevents an error on a fresh schema where
    # the role has not been created yet.
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aether_app') THEN
                GRANT INSERT ON audit_log TO aether_app;
            END IF;
        END
        $$
        """
    )


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS audit_log_tenant_write ON audit_log")
    op.execute("DROP POLICY IF EXISTS audit_log_tenant_read ON audit_log")
    op.execute("ALTER TABLE audit_log DISABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE audit_log NO FORCE ROW LEVEL SECURITY")
