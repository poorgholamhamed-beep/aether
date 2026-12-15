"""The quantum job body, shared by the inline path and the RQ worker.

Keeping the work in a plain function (no FastAPI, no RQ import at module scope)
means the same code runs in a worker, in a test, and in the API's inline mode.
"""

from __future__ import annotations

import logging
import os
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import bind_tenant
from app.models import (
    Decision,
    DecisionOutcome,
    EvidenceRecord,
    EvidenceStatus,
    Experiment,
    ExperimentStatus,
    Job,
    JobStatus,
    JobType,
)
from app.services import decision_engine as de
from app.services import experiments as experiments_service
from app.services.quantum import optimize_maxcut_candidate, run_maxcut_candidate
from app.services.evidence import build_record
from app.services.optimizer_events import OptimizerEventPublisher

logger = logging.getLogger(__name__)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def environment_snapshot() -> dict[str, Any]:
    """Everything needed to reproduce the run, recorded with the result.

    ``git_commit`` is read from the environment rather than shelled out to git:
    a worker should not depend on a git binary being present, and an unknown
    commit is recorded as "unknown" rather than guessed.
    """
    import platform
    import sys

    try:
        import qiskit
        from qiskit_aer import __version__ as aer_version
    except ImportError:  # pragma: no cover
        qiskit = None
        aer_version = "unavailable"

    return {
        "platform_version": settings.platform_version,
        "python_version": sys.version.split()[0],
        "qiskit_version": getattr(qiskit, "__version__", "unavailable"),
        "aer_version": aer_version,
        "simulator": "aer_simulator",
        "noise_model": "none",
        "git_commit": os.environ.get("AETHER_GIT_COMMIT", "unknown"),
        "os": platform.platform(),
    }


class JobRefused(RuntimeError):
    """The job cannot run: the contract forbids it, not the infrastructure."""



def _mark_failed_after_finalization(session: Session, job_id: uuid.UUID, tenant_id: uuid.UUID, exc: Exception) -> None:
    """Roll back incomplete evidence and record a failed terminal state."""
    session.rollback()
    try:
        bind_tenant(session, tenant_id)
        failed_job = session.execute(select(Job).where(Job.id == job_id)).scalar_one_or_none()
        if failed_job is None:
            return
        failed_job.status = JobStatus.FAILED
        failed_job.error = f"{type(exc).__name__}: {exc}"
        failed_experiment = session.execute(
            select(Experiment).where(Experiment.id == failed_job.experiment_id)
        ).scalar_one_or_none()
        if failed_experiment is not None:
            failed_experiment.status = ExperimentStatus.FAILED
        session.commit()
    except Exception:
        session.rollback()
        logger.exception("could not mark job failed after finalization error job=%s", job_id)


def _complete_quantum_run(
    session: Session,
    job: Job,
    experiment: Experiment,
    decision_row: Decision,
    spec: dict[str, Any],
    candidate_spec: dict[str, Any],
    problem: dict[str, Any],
    baseline_result: dict[str, Any],
    optimizer_config: dict[str, Any] | None,
    measurement: Any,
    publisher: OptimizerEventPublisher,
) -> dict[str, Any]:
    result = measurement.as_dict()
    job.result = result
    job.status = JobStatus.SUCCEEDED

    # The baseline the decision was made against, so the comparison uses the same
    # numbers the approval was based on rather than a fresh recomputation.
    quality = experiments_service.comparison_quality(baseline_result, result)
    comparison = de.compare(
        de.Baseline(
            instance_hash=problem.get("instance_hash", ""),
            cut_value=float(baseline_result.get("cut_value", 0.0)),
            exact=bool(baseline_result.get("exact", True)),
            approximation_gap=float(baseline_result.get("approximation_gap", 0.0)),
            method=str(baseline_result.get("method", "")),
            seed=baseline_result.get("seed"),
        ),
        quality.value,
    )

    experiment.status = ExperimentStatus.COMPARED
    session.flush()

    sections = {
        "specification": spec,
        "instance": {
            "instance_hash": problem.get("instance_hash", ""),
            "n_nodes": problem.get("n_nodes"),
            "n_edges": len(problem.get("edges", []) or []),
        },
        "baseline": baseline_result,
        "candidate": {
            "candidate_id": candidate_spec.get("id", "candidate-1"),
            "backend": candidate_spec.get("backend", "aer_simulator"),
            "qubits": candidate_spec.get("qubits"),
            "depth": candidate_spec.get("depth"),
            "shots": candidate_spec.get("shots"),
            "framework": candidate_spec.get("framework", "qiskit"),
            "optimizer": optimizer_config,
        },
        "decision": {
            "id": str(decision_row.id),
            "outcome": decision_row.outcome,
            "policy_version": decision_row.policy_version,
            "reason_codes": list(decision_row.reason_codes or []),
        },
        "quantum_run": result,
        "comparison": {
            "verdict": comparison.verdict.value,
            "relative_gain": comparison.relative_gain,
            "quality": {
                "value": quality.value,
                "provenance": quality.provenance.value,
                "ci95": list(quality.ci95 or ()),
                "method": quality.method,
                "shots": quality.shots,
                "seed": quality.seed,
            },
        },
        "environment": environment_snapshot(),
    }

    # Built through the evidence contract, not by hand: a record that does not
    # carry every required section never reaches the database.
    record_payload = build_record(
        experiment_id=str(experiment.id),
        tenant_id=str(job.tenant_id),
        created_at=_now_iso(),
        policy_version=decision_row.policy_version,
        sections=sections,
    )
    manifest = record_payload.to_dict()

    record = EvidenceRecord(
        experiment_id=experiment.id,
        tenant_id=job.tenant_id,
        sequence=1,
        status=EvidenceStatus.DRAFT,
        evidence_version=record_payload.evidence_version,
        policy_version=decision_row.policy_version,
        parent_hash=record_payload.parent_hash,
        manifest=manifest,
    )
    session.add(record)
    session.flush()

    # The record is finalized in one UPDATE, the only transition the immutability
    # trigger permits; its hashes are the ones the contract computed.
    record.content_hash = record_payload.content_hash
    record.manifest_hash = record_payload.manifest_hash
    record.status = EvidenceStatus.FINALIZED
    session.flush()

    experiment.status = ExperimentStatus.FINALIZED
    session.commit()

    try:
        publisher.publish("run_completed", status="SUCCEEDED")
    except Exception:
        # The experiment and immutable evidence are already committed. A monitor
        # event outage must be visible in logs, not roll back completed evidence.
        logger.exception("could not persist terminal optimizer event for completed job %s", job.id)

    return {
        "experiment_id": str(experiment.id),
        "job_id": str(job.id),
        "cut_value": result["cut_value"],
        "verdict": comparison.verdict.value,
        "content_hash": record.content_hash,
    }

def run_quantum_job(session: Session, job_id: uuid.UUID) -> dict[str, Any]:
    """Execute one approved quantum job and record the measurement.

    The approval is re-checked here rather than trusted from the queue. A job row
    that somehow exists without an approving decision is refused: the database
    CHECK constraint and this guard are deliberately independent, so a schema
    mistake alone cannot produce an unapproved run.
    """
    # Serialize duplicate workers with FOR NO KEY UPDATE, which remains compatible
    # with the event table's foreign-key key-share lock while inserts are committed.
    job = session.execute(
        select(Job).where(Job.id == job_id).with_for_update(key_share=True)
    ).scalar_one_or_none()
    if job is None:
        raise JobRefused(f"job {job_id} does not exist")
    job_tenant_id = job.tenant_id
    if job.type != JobType.QUANTUM:
        raise JobRefused(f"job {job_id} is a {job.type} job, not quantum")
    if job.status not in (JobStatus.QUEUED, JobStatus.RUNNING):
        raise JobRefused(f"job {job_id} is {job.status}, not runnable")

    bind_tenant(session, job.tenant_id)

    if job.approval_decision_id is None:
        raise JobRefused(f"job {job_id} has no approving decision")

    decision_row = session.execute(
        select(Decision).where(Decision.id == job.approval_decision_id)
    ).scalar_one_or_none()
    if decision_row is None:
        raise JobRefused(f"job {job_id} references a decision that does not exist")
    if (
        decision_row.experiment_id != job.experiment_id
        or decision_row.tenant_id != job.tenant_id
    ):
        raise JobRefused(
            f"job {job_id} references an approval for a different experiment or tenant"
        )
    if decision_row.outcome != DecisionOutcome.APPROVED:
        raise JobRefused(
            f"job {job_id} is backed by a {decision_row.outcome} decision"
        )

    experiment = session.execute(
        select(Experiment).where(Experiment.id == job.experiment_id)
    ).scalar_one()

    spec = experiment.specification or {}
    candidate_spec = spec.get("candidate", {}) or {}
    problem = spec.get("problem", {}) or {}
    optimizer_config = candidate_spec.get("optimizer")
    if optimizer_config is not None and not isinstance(optimizer_config, dict):
        raise JobRefused("candidate.optimizer must be an object")
    if optimizer_config is not None and optimizer_config.get("algorithm", "coordinate_pattern_search_v1") != "coordinate_pattern_search_v1":
        raise JobRefused("candidate.optimizer.algorithm is unsupported")

    # Use the same baseline the approval decision used for the live ratio and
    # final comparison; a non-exact baseline is not presented as an optimum.
    baseline_job = session.execute(
        select(Job).where(
            Job.experiment_id == experiment.id, Job.type == JobType.CLASSICAL
        )
    ).scalar_one_or_none()
    baseline_result = (baseline_job.result if baseline_job else None) or {}
    optimal_cut = (
        float(baseline_result.get("cut_value", 0.0))
        if baseline_result.get("exact", True)
        else None
    )

    job.status = JobStatus.RUNNING
    experiment.status = ExperimentStatus.QUANTUM_RUNNING
    session.flush()

    publisher = OptimizerEventPublisher(job.id, experiment.id, job.tenant_id)

    def publish_evaluation(evaluation: int, current: Any) -> None:
        ratio = (
            current.expected_cut / optimal_cut
            if optimal_cut is not None and optimal_cut > 0
            else None
        )
        publisher.publish(
            "evaluation",
            evaluation=evaluation,
            expected_cut=current.expected_cut,
            approximation_ratio=ratio,
            shots=current.shots,
            gamma=list(current.gamma),
            beta=list(current.beta),
            status="RUNNING",
        )

    def reserve_evaluation(evaluation: int) -> None:
        publisher.publish("evaluation_started", evaluation=evaluation, status="RUNNING")

    try:
        publisher.publish("run_started", status="RUNNING")
        prior_evaluations = publisher.prior_evaluations()
        run_kwargs = {
            "depth": int(candidate_spec.get("depth", 0)),
            "shots": int(candidate_spec.get("shots", 1024)),
            "seed": int(candidate_spec.get("seed", 0)),
            "backend": str(candidate_spec.get("backend", "aer_simulator")),
        }
        if optimizer_config is not None:
            total_budget = int(optimizer_config.get("max_evaluations", 8))
            remaining_budget = total_budget - prior_evaluations
            if remaining_budget <= 0:
                raise RuntimeError("optimizer evaluation budget was exhausted by an earlier worker attempt")
            if remaining_budget >= 3:
                measurement = optimize_maxcut_candidate(
                    problem,
                    **run_kwargs,
                    max_evaluations=remaining_budget,
                    initial_step=float(optimizer_config.get("initial_step", 0.25)),
                    on_evaluation_start=reserve_evaluation,
                    on_evaluation=publish_evaluation,
                )
                measurement.optimizer.update(
                    configured_max_evaluations=total_budget,
                    prior_attempt_evaluations=prior_evaluations,
                    attempt_evaluation_budget=remaining_budget,
                    actual_evaluations=prior_evaluations + measurement.optimizer["actual_evaluations"],
                )
            else:
                # The remainder can fund only a fresh validation, not a search
                # plus validation. Revalidate the best durable prior angles.
                prior_angles = publisher.best_prior_angles()
                gamma, beta = prior_angles if prior_angles is not None else (None, None)
                reserve_evaluation(1)
                measurement = run_maxcut_candidate(problem, **run_kwargs, gamma=gamma, beta=beta)
                publish_evaluation(1, measurement)
                measurement = replace(measurement, optimizer={
                    "algorithm": "coordinate_pattern_search_v1",
                    "configured_max_evaluations": total_budget,
                    "prior_attempt_evaluations": prior_evaluations,
                    "attempt_evaluation_budget": remaining_budget,
                    "actual_evaluations": prior_evaluations + 1,
                    "initial_step": float(optimizer_config.get("initial_step", 0.25)),
                    "selected_gamma": list(measurement.gamma),
                    "selected_beta": list(measurement.beta),
                    "validation_seed": measurement.seed,
                    "retry_validation_only": True,
                })
        else:
            if prior_evaluations >= 1:
                raise RuntimeError("fixed-angle evaluation budget was exhausted by an earlier worker attempt")
            reserve_evaluation(1)
            measurement = run_maxcut_candidate(problem, **run_kwargs)
            publish_evaluation(1, measurement)
    except Exception as exc:
        try:
            publisher.publish("run_failed", status="FAILED")
        except Exception:
            logger.exception("could not persist terminal optimizer event for failed job %s", job.id)
        job.status = JobStatus.FAILED
        job.error = f"{type(exc).__name__}: {exc}"
        experiment.status = ExperimentStatus.FAILED
        session.commit()
        raise

    try:
        return _complete_quantum_run(
            session, job, experiment, decision_row, spec, candidate_spec, problem,
            baseline_result, optimizer_config, measurement, publisher,
        )
    except Exception as exc:
        _mark_failed_after_finalization(session, job_id, job_tenant_id, exc)
        try:
            publisher.publish("run_failed", status="FAILED")
        except Exception:
            logger.exception("could not persist terminal optimizer event after finalization failure for job %s", job_id)
        raise


__all__ = ["JobRefused", "environment_snapshot", "run_quantum_job"]
