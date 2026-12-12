"""Authentication dependencies.

``get_principal`` is the only source of tenant context for a request. Every
protected route depends on it, and the tenant it returns is what gets bound to
the database session — never a tenant id taken from the request body or query.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import bind_tenant, bind_user, get_session
from app.core.security import TokenError, decode_token
from app.models import User, UserRole

bearer = HTTPBearer(auto_error=False)

ROLE_RANK = {
    UserRole.VIEWER: 0,
    UserRole.RESEARCHER: 1,
    UserRole.ADMIN: 2,
    UserRole.OWNER: 3,
}


@dataclass(frozen=True)
class Principal:
    user_id: uuid.UUID
    tenant_id: uuid.UUID
    role: str
    email: str

    @property
    def rank(self) -> int:
        return ROLE_RANK.get(self.role, -1)


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


def get_principal(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    session: Session = Depends(get_session),
) -> Principal:
    if credentials is None:
        raise _unauthorized("missing bearer token")

    try:
        payload = decode_token(credentials.credentials)
    except TokenError as exc:
        raise _unauthorized(str(exc)) from exc

    try:
        user_id = uuid.UUID(payload["sub"])
        tenant_id = uuid.UUID(payload["tenant_id"])
    except (KeyError, ValueError) as exc:
        raise _unauthorized("token claims are malformed") from exc

    bind_tenant(session, tenant_id)
    user = session.execute(
        select(User).where(User.id == user_id, User.tenant_id == tenant_id)
    ).scalar_one_or_none()

    if user is None or not user.is_active:
        raise _unauthorized("user not found or inactive")

    bind_user(session, user.id)
    return Principal(
        user_id=user.id, tenant_id=user.tenant_id, role=user.role, email=user.email
    )


def require_role(minimum: str):
    """Dependency factory: the caller's role must rank at least ``minimum``."""

    def dependency(principal: Principal = Depends(get_principal)) -> Principal:
        if principal.rank < ROLE_RANK.get(minimum, 99):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"requires role {minimum} or higher",
            )
        return principal

    return dependency


require_researcher = require_role(UserRole.RESEARCHER)
require_admin = require_role(UserRole.ADMIN)

__all__ = [
    "Principal",
    "get_principal",
    "require_admin",
    "require_researcher",
    "require_role",
]
