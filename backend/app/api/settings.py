"""Tenant policies, backend catalogue and the dashboard summary."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import Principal, require_admin, require_researcher
from app.core.config import settings
from app.core.database import bind_tenant, get_session
from app.models import (
    Decision,
    DecisionOutcome,
    EvidenceRecord,
    Experiment,
    ExperimentStatus,
    Policy,
    UserRole,
)
from app.schemas import BackendInfo, PolicyOut, PolicyUpsert

router = APIRouter(tags=["settings"])


# --------------------------------------------------------------------------- #
# Policies
# --------------------------------------------------------------------------- #


@router.get("/settings/policies", response_model=list[PolicyOut])
def list_policies(
    principal: Principal = Depends(require_researcher),
    session: Session = Depends(get_session),
) -> list[Policy]:
    bind_tenant(session, principal.tenant_id)
    rows = session.execute(
        select(Policy).where(Policy.tenant_id == principal.tenant_id).order_by(Policy.code)
    ).scalars().all()
    return list(rows)


@router.post("/settings/policies", response_model=PolicyOut)
def upsert_policy(
    payload: PolicyUpsert,
    principal: Principal = Depends(require_admin),
    session: Session = Depends(get_session),
) -> Policy:
    """Create or replace a tenant policy.

    Policies are **data**, never executable rules: they cannot change a reason
    code, an outcome rule, or a platform ceiling. That is enforced by the decision
    engine being a pure function over code-defined constants.
    """
    bind_tenant(session, principal.tenant_id)
    existing = session.execute(
        select(Policy).where(
            Policy.tenant_id == principal.tenant_id, Policy.code == payload.code
        )
    ).scalar_one_or_none()

    if existing is None:
        existing = Policy(
            tenant_id=principal.tenant_id,
            code=payload.code,
            value=payload.value,
            is_hard=payload.is_hard,
        )
        session.add(existing)
    else:
        if existing.is_hard and not payload.is_hard:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="a hard policy cannot be relaxed by the API",
            )
        existing.value = payload.value
        existing.is_hard = payload.is_hard

    session.commit()
    # SET LOCAL is transaction-scoped: re-bind before reading again.
    bind_tenant(session, principal.tenant_id)
    session.refresh(existing)
    return existing


# --------------------------------------------------------------------------- #
# Backends
# --------------------------------------------------------------------------- #


@router.get("/backends", response_model=list[BackendInfo])
def list_backends(principal: Principal = Depends(require_researcher)) -> list[BackendInfo]:
    return [
        BackendInfo(
            name="aer_simulator",
            kind="simulator",
            available=True,
            max_qubits=20,
            description="Qiskit Aer ideal simulator. The MVP's only execution target.",
        ),
        BackendInfo(
            name="aer_simulator_noisy",
            kind="simulator",
            available=False,
            max_qubits=20,
            description="Aer with a noise model. Deferred to a later phase.",
        ),
        BackendInfo(
            name="ibm_hardware",
            kind="hardware",
            available=False,
            max_qubits=0,
            description="Real hardware. Not part of the MVP; requires human approval.",
        ),
    ]


# --------------------------------------------------------------------------- #
# Dashboard
# --------------------------------------------------------------------------- #


@router.get("/dashboard/summary")
def dashboard_summary(
    principal: Principal = Depends(require_researcher),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    bind_tenant(session, principal.tenant_id)
    tid = principal.tenant_id

    total = session.execute(
        select(func.count()).select_from(Experiment).where(Experiment.tenant_id == tid)
    ).scalar_one()

    by_status = dict(
        session.execute(
            select(Experiment.status, func.count())
            .where(Experiment.tenant_id == tid)
            .group_by(Experiment.status)
        ).all()
    )

    by_outcome = dict(
        session.execute(
            select(Decision.outcome, func.count())
            .where(Decision.tenant_id == tid)
            .group_by(Decision.outcome)
        ).all()
    )

    finalized = session.execute(
        select(func.count())
        .select_from(EvidenceRecord)
        .where(EvidenceRecord.tenant_id == tid, EvidenceRecord.status == "FINALIZED")
    ).scalar_one()

    return {
        "experiments_total": total,
        "experiments_by_status": {k: v for k, v in by_status.items()},
        "decisions_by_outcome": {
            outcome: by_outcome.get(outcome, 0) for outcome in DecisionOutcome.ALL
        },
        "evidence_finalized": finalized,
        "policy_version": settings.policy_version,
        "platform_version": settings.platform_version,
        "roles": list(UserRole.ALL),
    }
