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
    ScientificPilot,
)
from app.schemas import (
    DecisionOut,
    ExperimentCreate,
    ExperimentList,
    ExperimentOut,
    SubmitResponse,
    PilotRequest,
    PilotResponse,
)
from app.services import baseline as baseline_service
from app.services.runner import JobRefused, run_quantum_job
from app.services import decision_engine
from app.services.decision_engine import (
    DecisionNotApproved,
    Outcome,
    require_approval,
)
from app.services.experiments import build_evaluation, instance_hash, comparison_quality
from app.services.evidence import digest
from app.services.quantum import run_maxcut_candidate

logger = logging.getLogger("aether.api")

router = APIRouter(prefix="/experiments", tags=["experiments"])


def _get_owned(
    session: Session, experiment_id: uuid.UUID, principal: Principal, *, for_update: bool = False
) -> Experiment:
    """Fetch an experiment inside the caller's tenant.

    RLS already blocks other tenants' rows; this also enforces the tenant_id
    filter explicitly so the failure mode is a clean 404 rather than an empty read.
    """
    query = select(Experiment).where(
        Experiment.id == experiment_id, Experiment.tenant_id == principal.tenant_id
    )
    if for_update:
        query = query.with_for_update()
    experiment = session.execute(query).scalar_one_or_none()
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


@router.post("/{experiment_id}/pilot", response_model=PilotResponse)
def create_scientific_pilot(
    experiment_id: uuid.UUID,
    payload: PilotRequest,
    principal: Principal = Depends(require_researcher),
    session: Session = Depends(get_session),
) -> PilotResponse:
    """Run or retrieve an explicitly requested, shot/depth-capped simulator pilot.

    This route persists a distinct pilot measurement and a typed estimate on the
    draft for normal submit-time evaluation. It does not create a decision, evidence
    record, or job. Repeated identical requests return the same row.
    """
    bind_tenant(session, principal.tenant_id)
    experiment = _get_owned(session, experiment_id, principal, for_update=True)
    if experiment.status != ExperimentStatus.DRAFT:
        raise HTTPException(status_code=409, detail="pilots are only allowed for DRAFT experiments")
    spec = experiment.specification or {}
    problem = spec.get("problem", {})
    candidate = spec.get("candidate", {})
    n = int(problem.get("n_nodes", 0))
    if n < 2 or n > 16:
        raise HTTPException(status_code=422, detail="pilot supports graphs with 2 to 16 nodes")
    if candidate.get("backend", payload.backend) != payload.backend:
        raise HTTPException(status_code=422, detail="pilot backend must match candidate backend")
    request = {"seed": payload.seed, "shots": payload.shots, "depth": payload.depth, "backend": payload.backend}
    request_hash = digest({"instance_hash": problem.get("instance_hash", ""), "request": request})
    existing = session.execute(select(ScientificPilot).where(
        ScientificPilot.experiment_id == experiment.id,
        ScientificPilot.tenant_id == principal.tenant_id,
        ScientificPilot.request_hash == request_hash,
    )).scalar_one_or_none()
    if existing is not None:
        return PilotResponse.model_validate(existing, from_attributes=True)

    try:
        measured = run_maxcut_candidate(problem, depth=payload.depth, shots=payload.shots,
                                        seed=payload.seed, backend=payload.backend)
        baseline = baseline_service.run_maxcut_baseline(problem)
        quality = comparison_quality(baseline, measured.as_dict())
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=422, detail=f"pilot could not be run: {exc}") from exc
    result = {
        "status": "pilot_only", "provenance": "measured", "method": "qaoa_aer",
        "instance_hash": problem.get("instance_hash", ""), "graph_hash": problem.get("instance_hash", ""),
        "request": request, "measurement": measured.as_dict(),
        "quality_vs_baseline": {"value": quality.value, "ci95": list(quality.ci95 or ()),
            "method": quality.method, "provenance": "measured", "shots": quality.shots, "seed": quality.seed},
        "baseline": baseline,
        "parameter_provenance": {"gamma": list(measured.gamma), "beta": list(measured.beta),
            "source": "deterministic_qaoa_initial_schedule", "circuit_depth": measured.depth,
            "qubits": measured.qubits, "backend": measured.backend,
            "simulator_version": measured.simulator_version},
        "decision_effect": "none", "full_run_queued": False,
    }
    row = ScientificPilot(tenant_id=principal.tenant_id, experiment_id=experiment.id,
                          request_hash=request_hash, result=result)
    session.add(row)
    session.flush()
    # The decision engine consumes only a pre-run estimate. Preserve that type
    # explicitly; the raw pilot remains a distinct measured record and never
    # becomes a full-run measurement or evidence manifest.
    candidate = dict(candidate)
    candidate["quality_estimate"] = {
        "value": quality.value,
        "ci95": list(quality.ci95 or (quality.value, quality.value)),
        "provenance": "estimated",
        "method": "bounded_pilot_estimate_from_measured_outcomes",
        "shots": quality.shots,
        "seed": quality.seed,
        "source_pilot_id": str(row.id),
    }
    spec["candidate"] = candidate
    experiment.specification = spec
    session.commit()
    bind_tenant(session, principal.tenant_id)
    session.refresh(row)
    return PilotResponse.model_validate(row, from_attributes=True)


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
    experiment = _get_owned(session, experiment_id, principal, for_update=True)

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
            # If Redis is unreachable the job simply stays queued rather than the
            # submission failing — the approval is durable, the delivery is not.
            try:
                from app.worker import enqueue

                enqueue(Redis.from_url(settings.redis_url), job_id, principal.tenant_id)
                detail = "approved: quantum job queued"
            except Exception as exc:
                logger.warning("could not enqueue job %s: %s", job_id, exc)
                detail = "approved: quantum job queued (queue unreachable, not delivered)"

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
