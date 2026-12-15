"""scoped login lookup function

Revision ID: 0003_auth_user_lookup
Revises: 0002_audit_log_rls
Create Date: 2026-12-15

Login runs before a tenant is known. With RLS in force on ``users``, an
unscoped ``SELECT ... WHERE email = ...`` returns no rows, so login cannot
resolve an account. Widening the tenant policy would expose every user row;
this function instead grants the app role a single, narrow operation: return
the candidate rows for one exact email address.

The function is SECURITY DEFINER and owned by the migration role (a superuser
in the documented compose/local setup), so it can read ``users`` while the app
role cannot. It is revoked from PUBLIC and granted only to ``aether_app``.
"""
from __future__ import annotations

from alembic import op


revision = "0003_auth_user_lookup"
down_revision = "0002_audit_log_rls"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # FORCE ROW LEVEL SECURITY applies even to the table owner, so the function
    # owner must be able to bypass RLS; otherwise login stays broken silently.
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_roles
                WHERE rolname = current_user AND (rolsuper OR rolbypassrls)
            ) THEN
                RAISE EXCEPTION
                    'migration 0003 must run as a superuser or BYPASSRLS role';
            END IF;
        END
        $$
        """
    )
    op.execute(
        """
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
    )
    op.execute(
        "REVOKE ALL ON FUNCTION auth_lookup_user_candidates(text) FROM PUBLIC"
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aether_app') THEN
                EXECUTE 'GRANT EXECUTE ON FUNCTION auth_lookup_user_candidates(text) TO aether_app';
            END IF;
        END
        $$
        """
    )


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS auth_lookup_user_candidates(text)")