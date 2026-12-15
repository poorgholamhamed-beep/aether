"""Evidence retrieval and verification endpoints."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import Principal, require_researcher
from app.core.database import bind_tenant, get_session
from app.models import EvidenceRecord, Experiment
from app.schemas import EvidenceOut, EvidenceVerifyResult
from app.services.evidence import (
    EvidenceError,
    IntegrityViolation,
    verify_chain,
    verify_persisted_metadata,
)

router = APIRouter(tags=["evidence"])


def _owned_experiment(session: Session, experiment_id: uuid.UUID, principal: Principal) -> Experiment:
    experiment = session.execute(
        select(Experiment).where(
            Experiment.id == experiment_id, Experiment.tenant_id == principal.tenant_id
        )
    ).scalar_one_or_none()
    if experiment is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="experiment not found")
    return experiment


@router.get("/experiments/{experiment_id}/evidence", response_model=list[EvidenceOut])
def list_evidence(
    experiment_id: uuid.UUID,
    principal: Principal = Depends(require_researcher),
    session: Session = Depends(get_session),
) -> list[EvidenceRecord]:
    bind_tenant(session, principal.tenant_id)
    _owned_experiment(session, experiment_id, principal)
    rows = session.execute(
        select(EvidenceRecord)
        .where(
            EvidenceRecord.experiment_id == experiment_id,
            EvidenceRecord.tenant_id == principal.tenant_id,
        )
        .order_by(EvidenceRecord.sequence)
    ).scalars().all()
    return list(rows)


@router.get("/evidence/{evidence_id}", response_model=EvidenceOut)
def get_evidence(
    evidence_id: uuid.UUID,
    principal: Principal = Depends(require_researcher),
    session: Session = Depends(get_session),
) -> EvidenceRecord:
    bind_tenant(session, principal.tenant_id)
    row = session.execute(
        select(EvidenceRecord).where(
            EvidenceRecord.id == evidence_id,
            EvidenceRecord.tenant_id == principal.tenant_id,
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="evidence record not found")
    return row


@router.get(
    "/experiments/{experiment_id}/evidence/verify", response_model=EvidenceVerifyResult
)
def verify_experiment_evidence(
    experiment_id: uuid.UUID,
    principal: Principal = Depends(require_researcher),
    session: Session = Depends(get_session),
) -> EvidenceVerifyResult:
    """Recompute every hash and check the chain for one experiment."""
    bind_tenant(session, principal.tenant_id)
    _owned_experiment(session, experiment_id, principal)

    rows = session.execute(
        select(EvidenceRecord)
        .where(
            EvidenceRecord.experiment_id == experiment_id,
            EvidenceRecord.tenant_id == principal.tenant_id,
        )
        .order_by(EvidenceRecord.sequence)
    ).scalars().all()

    problems: list[str] = []
    for row in rows:
        if row.status != "FINALIZED":
            continue
        try:
            verify_persisted_metadata(
                row.manifest,
                {
                    "experiment_id": row.experiment_id,
                    "tenant_id": row.tenant_id,
                    "evidence_version": row.evidence_version,
                    "policy_version": row.policy_version,
                    "parent_hash": row.parent_hash,
                    "content_hash": row.content_hash,
                    "manifest_hash": row.manifest_hash,
                },
            )
        except (IntegrityViolation, EvidenceError) as exc:
            problems.append(f"record {row.sequence}: {exc}")

    try:
        verify_chain([r.manifest for r in rows if r.status == "FINALIZED"])
    except (IntegrityViolation, EvidenceError) as exc:
        problems.append(f"chain: {exc}")

    return EvidenceVerifyResult(
        verified=not problems, records_checked=len(rows), problems=problems
    )
