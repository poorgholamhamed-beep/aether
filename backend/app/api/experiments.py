"""Experiment lifecycle: create, list, read, submit.

Submission runs the classical baseline and the decision engine. The quantum job is
queued **only** through ``require_approval`` — the same guard the tests exercise —
so a REJECTED or INCONCLUSIVE decision has no path to execution.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from redis import Redis

from app.api.deps import Principal, require_researcher
from app.core.config import settings
from app.core.database import bind_tenant, get_session
from app.models import (
    AuditLog,
    Decision,
    Experiment,
    ExperimentStatus,
    Job,
    JobStatus,
    JobType,
)
from app.schemas import (
    DecisionOut,
    ExperimentCreate,
    ExperimentList,
    ExperimentOut,
    SubmitResponse,
)
from app.services import baseline as baseline_service
from app.services.runner import JobRefused, run_quantum_job
from app.services import decision_engine
from app.services.decision_engine import (
    DecisionNotApproved,
    Outcome,
    require_approval,
)
from app.services.experiments import build_evaluation, instance_hash

logger = logging.getLogger("aether.api")

router = APIRouter(prefix="/experiments", tags=["experiments"])


def _get_owned(session: Session, experiment_id: uuid.UUID, principal: Principal) -> Experiment:
    """Fetch an experiment inside the caller's tenant.

    RLS already blocks other tenants' rows; this also enforces the tenant_id
    filter explicitly so the failure mode is a clean 404 rather than an empty read.
    """
    experiment = session.execute(
        select(Experiment).where(
            Experiment.id == experiment_id, Experiment.tenant_id == principal.tenant_id
        )
    ).scalar_one_or_none()
    if experiment is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="experiment not found")
    return experiment


@router.post("", response_model=ExperimentOut, status_code=status.HTTP_201_CREATED)
def create_experiment(
    payload: ExperimentCreate,
    principal: Principal = Depends(require_researcher),
    session: Session = Depends(get_session),
) -> Experiment:
    bind_tenant(session, principal.tenant_id)
    spec: dict[str, Any] = payload.specification.model_dump(mode="json")
    spec["problem"]["instance_hash"] = instance_hash(spec["problem"])

    experiment = Experiment(
        tenant_id=principal.tenant_id,
        user_id=principal.user_id,
        name=payload.name,
        status=ExperimentStatus.DRAFT,
        specification=spec,
    )
    session.add(experiment)
    session.flush()
    session.add(
        AuditLog(
            tenant_id=principal.tenant_id,
            user_id=principal.user_id,
            action="experiment.create",
            target=str(experiment.id),
        )
    )
    session.commit()
    # Re-bind: `SET LOCAL` is transaction-scoped, so after a commit the tenant
    # context is gone and any further read would be denied by RLS.
    bind_tenant(session, principal.tenant_id)
    session.refresh(experiment)
    return experiment


@router.get("", response_model=ExperimentList)
def list_experiments(
    principal: Principal = Depends(require_researcher),
    session: Session = Depends(get_session),
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> ExperimentList:
    bind_tenant(session, principal.tenant_id)
    query = select(Experiment).where(Experiment.tenant_id == principal.tenant_id)
    count_query = select(func.count()).select_from(Experiment).where(
        Experiment.tenant_id == principal.tenant_id
    )
    if status_filter:
        query = query.where(Experiment.status == status_filter)
        count_query = count_query.where(Experiment.status == status_filter)

    total = session.execute(count_query).scalar_one()
    rows = (
        session.execute(
            query.order_by(Experiment.created_at.desc()).limit(limit).offset(offset)
        )
        .scalars()
        .all()
    )
    return ExperimentList(
        items=[ExperimentOut.model_validate(r) for r in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/{experiment_id}", response_model=ExperimentOut)
def get_experiment(
    experiment_id: uuid.UUID,
    principal: Principal = Depends(require_researcher),
    session: Session = Depends(get_session),
) -> Experiment:
    bind_tenant(session, principal.tenant_id)
    return _get_owned(session, experiment_id, principal)


@router.post("/{experiment_id}/submit", response_model=SubmitResponse)
def submit_experiment(
    experiment_id: uuid.UUID,
    principal: Principal = Depends(require_researcher),
    session: Session = Depends(get_session),
) -> SubmitResponse:
    # Bind inside a transaction that is certainly open. The runner commits partway
    # through this request, which ends the transaction `SET LOCAL` was scoped to;
    # if the bind ran outside one, the commit would close the implicit transaction
    # and every later statement would run with no tenant at all -- RLS then hides
    # the row from its own request, and the quantum job silently never runs.
    if not session.in_transaction():
        session.begin()
    bind_tenant(session, principal.tenant_id)
    experiment = _get_owned(session, experiment_id, principal)

    if experiment.status != ExperimentStatus.DRAFT:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"experiment is {experiment.status}, only DRAFT can be submitted",
        )

    spec = experiment.specification

    # -- classical baseline, run inline for MVP (RQ worker lands in Phase 4) -- #
    experiment.status = ExperimentStatus.BASELINE_RUNNING
    session.flush()

    baseline_job = Job(
        experiment_id=experiment.id,
        tenant_id=principal.tenant_id,
        type=JobType.CLASSICAL,
        status=JobStatus.RUNNING,
        configuration={"problem": spec["problem"]},
    )
    session.add(baseline_job)
    session.flush()

    try:
        baseline_result = baseline_service.run_maxcut_baseline(spec["problem"])
    except Exception as exc:  # pragma: no cover - defensive
        baseline_job.status = JobStatus.FAILED
        baseline_job.error = str(exc)
        experiment.status = ExperimentStatus.FAILED
        session.commit()
        raise HTTPException(status_code=500, detail="baseline computation failed") from exc

    baseline_job.status = JobStatus.SUCCEEDED
    baseline_job.result = baseline_result
    experiment.status = ExperimentStatus.BASELINE_DONE
    session.flush()

    # -- decision ------------------------------------------------------------ #
    evaluation = build_evaluation(spec, baseline_result)
    decision = decision_engine.evaluate(evaluation)

    decision_row = Decision(
        experiment_id=experiment.id,
        tenant_id=principal.tenant_id,
        outcome=decision.outcome.value,
        reason_codes=list(decision.codes()),
        findings=[f.as_dict() for f in decision.findings],
        policy_version=decision.policy_version,
        detail=decision.as_dict(),
    )
    session.add(decision_row)
    experiment.status = ExperimentStatus.DECIDED
    session.flush()

    # -- the only path to a quantum job -------------------------------------- #
    job_id: uuid.UUID | None = None
    detail = "decision recorded"

    if decision.outcome is Outcome.APPROVED:
        try:
            require_approval(decision)
        except DecisionNotApproved as exc:  # pragma: no cover - contract guard
            raise HTTPException(status_code=500, detail=str(exc)) from exc

        quantum_job = Job(
            experiment_id=experiment.id,
            tenant_id=principal.tenant_id,
            type=JobType.QUANTUM,
            status=JobStatus.QUEUED,
            configuration={"candidate": spec.get("candidate", {})},
            approval_decision_id=decision_row.id,
        )
        session.add(quantum_job)
        session.flush()
        job_id = quantum_job.id
        detail = "approved: quantum job queued"
    elif decision.outcome is Outcome.INCONCLUSIVE:
        detail = "inconclusive: no quantum run; see reason codes"
    else:
        detail = "rejected: see reason codes"

    session.add(
        AuditLog(
            tenant_id=principal.tenant_id,
            user_id=principal.user_id,
            action="experiment.submit",
            target=str(experiment.id),
            detail={
                "outcome": decision.outcome.value,
                "reason_codes": list(decision.codes()),
                "policy_version": settings.policy_version,
            },
        )
    )
    session.commit()

    # -- run the approved quantum job ---------------------------------------- #
    # Phase 4 runs it inline; the RQ worker (app/worker.py) picks up the same job
    # row when a queue is configured. The approval is re-checked inside the runner,
    # so this call cannot widen the contract.
    if job_id is not None:
        if settings.run_jobs_inline:
            bind_tenant(session, principal.tenant_id)
            try:
                outcome = run_quantum_job(session, job_id)
            except JobRefused as exc:  # pragma: no cover - contract guard
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except Exception as exc:
                # The job row and experiment already record the failure; the client
                # still gets the submitted experiment so it can inspect the evidence.
                detail = f"approved, but the quantum run failed: {type(exc).__name__}"
            else:
                detail = f"finalized: verdict {outcome['verdict']}"
            # The runner commits, which ends the transaction the tenant context was
            # scoped to; re-bind before reading the row back.
            bind_tenant(session, principal.tenant_id)
            session.refresh(experiment)
        else:
            # Queue mode: the job row is already QUEUED and the worker will run it.
            # If dispatch cannot be confirmed, the approval remains durable and
            # the response points at the tenant-scoped retry endpoint below.
            try:
                from app.worker import enqueue

                enqueue(Redis.from_url(settings.redis_url), job_id, principal.tenant_id)
                detail = "approved: quantum job queued"
            except Exception as exc:
                logger.warning("could not enqueue job %s: %s", job_id, exc)
                detail = (
                    "approved: delivery unconfirmed; retry with POST "
                    f"/api/v1/experiments/{experiment.id}/jobs/{job_id}/retry "
                    "when the queue is available"
                )

    return SubmitResponse(
        experiment_id=experiment.id,
        status=experiment.status,
        job_id=job_id,
        detail=detail,
    )


@router.get("/{experiment_id}/decision", response_model=DecisionOut)
def get_decision(
    experiment_id: uuid.UUID,
    principal: Principal = Depends(require_researcher),
    session: Session = Depends(get_session),
) -> Decision:
    bind_tenant(session, principal.tenant_id)
    _get_owned(session, experiment_id, principal)
    decision = session.execute(
        select(Decision)
        .where(Decision.experiment_id == experiment_id, Decision.tenant_id == principal.tenant_id)
        .order_by(Decision.created_at.desc())
    ).scalars().first()
    if decision is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="no decision recorded")
    return decision


@router.get("/{experiment_id}/jobs")
def list_jobs(
    experiment_id: uuid.UUID,
    principal: Principal = Depends(require_researcher),
    session: Session = Depends(get_session),
) -> list[dict[str, Any]]:
    bind_tenant(session, principal.tenant_id)
    _get_owned(session, experiment_id, principal)
    jobs = session.execute(
        select(Job)
        .where(Job.experiment_id == experiment_id, Job.tenant_id == principal.tenant_id)
        .order_by(Job.created_at)
    ).scalars().all()
    return [
        {
            "id": str(j.id),
            "type": j.type,
            "status": j.status,
            "error": j.error,
            "created_at": j.created_at.isoformat(),
        }
        for j in jobs
    ]


@router.post("/{experiment_id}/jobs/{job_id}/retry", response_model=SubmitResponse)
def retry_queued_job(
    experiment_id: uuid.UUID,
    job_id: uuid.UUID,
    principal: Principal = Depends(require_researcher),
    session: Session = Depends(get_session),
) -> SubmitResponse:
    """Retry delivery of the same approved job; never re-evaluate or re-approve it."""
    bind_tenant(session, principal.tenant_id)
    experiment = _get_owned(session, experiment_id, principal)
    job = session.execute(
        select(Job).where(
            Job.id == job_id,
            Job.experiment_id == experiment_id,
            Job.tenant_id == principal.tenant_id,
        )
    ).scalar_one_or_none()
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="job not found")
    if job.type != JobType.QUANTUM or job.status != JobStatus.QUEUED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="only a queued quantum job can be retried",
        )
    decision = session.get(Decision, job.approval_decision_id) if job.approval_decision_id else None
    if decision is None or decision.outcome != Outcome.APPROVED.value:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="the queued job has no persisted APPROVED decision",
        )

    session.add(
        AuditLog(
            tenant_id=principal.tenant_id,
            user_id=principal.user_id,
            action="experiment.quantum_job.retry_dispatch",
            target=str(job.id),
            detail={"approval_decision_id": str(decision.id)},
        )
    )
    session.commit()

    try:
        from app.worker import enqueue

        enqueue(Redis.from_url(settings.redis_url), job.id, principal.tenant_id)
        detail = "approved: queued job delivery confirmed"
    except Exception as exc:
        logger.warning("could not confirm dispatch for queued job %s: %s", job.id, exc)
        detail = "approved: delivery remains unconfirmed; retry this endpoint when the queue is available"

    return SubmitResponse(
        experiment_id=experiment.id,
        status=experiment.status,
        job_id=job.id,
        detail=detail,
    )
