"""Registration, login and token refresh.

Registration is the one place that legitimately runs without a tenant context:
it creates the tenant and its owner in a single transaction. The database role
used here is the same one, so the RLS policy on ``users`` has an explicit INSERT
exception for rows whose tenant was just created — see the migration.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import bind_tenant, clear_context, get_session
from app.core.security import (
    TokenError,
    create_access_token,
    create_refresh_token,
    decode_token,
    hash_password,
    verify_password,
)
from app.api.deps import Principal, require_researcher
from app.models import AuditLog, Tenant, User, UserRole
from app.schemas import LoginRequest, RefreshRequest, RegisterRequest, TokenPair, UserOut

router = APIRouter(prefix="/auth", tags=["auth"])


def _token_pair(user: User) -> TokenPair:
    return TokenPair(
        access_token=create_access_token(
            user_id=user.id, tenant_id=user.tenant_id, role=user.role
        ),
        refresh_token=create_refresh_token(user_id=user.id, tenant_id=user.tenant_id),
        expires_in=settings.access_token_ttl_minutes * 60,
    )


@router.get("/me", response_model=UserOut)
def me(
    principal: Principal = Depends(require_researcher),
    session: Session = Depends(get_session),
) -> User:
    """The caller's own account. The UI uses it to show who is signed in."""
    bind_tenant(session, principal.tenant_id)
    user = session.execute(
        select(User).where(User.id == principal.user_id)
    ).scalar_one_or_none()
    if user is None:  # pragma: no cover - a valid token for a deleted user
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="account not found")
    return user


@router.post("/register", response_model=TokenPair, status_code=status.HTTP_201_CREATED)
def register(payload: RegisterRequest, session: Session = Depends(get_session)) -> TokenPair:
    tenant_name = (payload.tenant_name or payload.email.split("@")[0]).strip()
    tenant = Tenant(id=uuid.uuid4(), name=f"{tenant_name}-{uuid.uuid4().hex[:8]}")
    user = User(
        id=uuid.uuid4(),
        tenant_id=tenant.id,
        email=payload.email.lower(),
        role=UserRole.OWNER,
        hashed_password=hash_password(payload.password),
    )

    # The tenant context must exist before the flush inserts these rows: both
    # tables enforce tenant isolation, including for the first user of a tenant.
    bind_tenant(session, tenant.id)
    session.add(tenant)
    session.add(user)
    session.add(
        AuditLog(
            tenant_id=tenant.id,
            user_id=user.id,
            action="user.register",
            target=str(user.id),
        )
    )
    try:
        session.commit()
    except IntegrityError as exc:  # pragma: no cover - uuid collision is theoretical
        session.rollback()
        raise HTTPException(status_code=409, detail="could not create the account") from exc

    return _token_pair(user)


@router.post("/login", response_model=TokenPair)
def login(payload: LoginRequest, session: Session = Depends(get_session)) -> TokenPair:
    # A pooled connection may still carry a previous request's tenant. Login runs
    # before any tenant is known, so it must start from an empty context.
    clear_context(session)
    email = payload.email.lower()
    # RLS hides users without a tenant context. The scoped function is the only
    # read path available before login knows which tenant to bind; it returns
    # candidates for this exact email and nothing else.
    candidates = session.execute(
        text(
            "SELECT id, tenant_id, role, hashed_password, is_active "
            "FROM auth_lookup_user_candidates(:email)"
        ),
        {"email": email},
    ).mappings().all()

    # Compare against every candidate so timing does not reveal which accounts exist.
    matched = None
    for candidate in candidates:
        password_ok = verify_password(payload.password, candidate["hashed_password"])
        if password_ok and candidate["is_active"]:
            matched = candidate

    if matched is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    bind_tenant(session, matched["tenant_id"])
    user = session.execute(select(User).where(User.id == matched["id"])).scalar_one_or_none()
    if user is None or not user.is_active:  # pragma: no cover - changed mid-login
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    session.add(
        AuditLog(
            tenant_id=user.tenant_id,
            user_id=user.id,
            action="user.login",
            target=str(user.id),
        )
    )
    session.commit()
    return _token_pair(user)


@router.post("/refresh", response_model=TokenPair)
def refresh(payload: RefreshRequest, session: Session = Depends(get_session)) -> TokenPair:
    try:
        claims = decode_token(payload.refresh_token, expected_type="refresh")
    except TokenError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc

    tenant_id = uuid.UUID(claims["tenant_id"])
    # Start from a clean context: a pooled connection can still carry the tenant
    # of whichever request used it last.
    clear_context(session)
    bind_tenant(session, tenant_id)
    user = session.execute(
        select(User).where(User.id == uuid.UUID(claims["sub"]), User.tenant_id == tenant_id)
    ).scalar_one_or_none()

    if user is None or not user.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="user is not active")
    return _token_pair(user)
