"""Database engine, session factory and the tenant-scoped session context.

Tenant isolation is enforced at two levels:

1. **Application level** — every request gets a session whose
   ``app.current_tenant`` setting is bound for its transaction, and repository
   helpers refuse to run without it.
2. **Database level** — PostgreSQL Row Level Security policies compare each row's
   ``tenant_id`` against ``current_setting('app.current_tenant')``. A bug in the
   application layer therefore still cannot read another tenant's rows.

The setting is bound with ``SET LOCAL`` so it cannot leak across pooled connections.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import settings

engine = create_engine(
    settings.database_url,
    echo=settings.database_echo,
    pool_pre_ping=True,
    future=True,
)

SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)

# The role used by the application. It must NOT be the table owner and must NOT
# have BYPASSRLS, or the policies are silently skipped. See the migration.
APP_ROLE = "aether_app"


# A sentinel that is valid UUID syntax but matches no row. Clearing the context to
# '' would make the RLS policy's ``::uuid`` cast raise; the sentinel fails closed
# without erroring, so a cleared context behaves exactly like a missing one.
NO_TENANT = "00000000-0000-0000-0000-000000000000"


def bind_tenant(session: Session, tenant_id: uuid.UUID | str) -> None:
    """Bind the tenant for the current transaction.

    ``SET LOCAL`` is transaction-scoped: the value resets on commit/rollback, so a
    pooled connection can never carry one tenant's context into another's request.
    """
    session.execute(
        text("SELECT set_config('app.current_tenant', :tid, true)"),
        {"tid": str(tenant_id)},
    )


def bind_user(session: Session, user_id: uuid.UUID | str) -> None:
    session.execute(
        text("SELECT set_config('app.current_user', :uid, true)"),
        {"uid": str(user_id)},
    )


def clear_context(session: Session) -> None:
    """Drop the tenant context without leaving an invalid UUID behind."""
    session.execute(
        text("SELECT set_config('app.current_tenant', :tid, true)"), {"tid": NO_TENANT}
    )
    session.execute(
        text("SELECT set_config('app.current_user', :uid, true)"), {"uid": NO_TENANT}
    )


def current_tenant(session: Session) -> str | None:
    value = session.execute(text("SELECT current_setting('app.current_tenant', true)")).scalar()
    if not value or value == NO_TENANT:
        return None
    return value


@contextmanager
def tenant_session(tenant_id: uuid.UUID | str, user_id: uuid.UUID | str | None = None) -> Iterator[Session]:
    """Open a session with the tenant context bound, and reset it afterwards."""
    session = SessionLocal()
    try:
        bind_tenant(session, tenant_id)
        if user_id is not None:
            bind_user(session, user_id)
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_session() -> Iterator[Session]:
    """FastAPI dependency for the unscoped session (auth bootstrap only)."""
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


__all__ = [
    "APP_ROLE",
    "NO_TENANT",
    "SessionLocal",
    "bind_tenant",
    "bind_user",
    "clear_context",
    "current_tenant",
    "engine",
    "get_session",
    "tenant_session",
]
