"""The quantum job body, shared by the inline path and the RQ worker.

Keeping the work in a plain function (no FastAPI, no RQ import at module scope)
means the same code runs in a worker, in a test, and in the API's inline mode.
"""

from __future__ import annotations

import os
import uuid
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
from app.services.quantum import run_maxcut_candidate
from app.services.evidence import build_record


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


def run_quantum_job(session: Session, job_id: uuid.UUID) -> dict[str, Any]:
    """Execute one approved quantum job and record the measurement.

    The approval is re-checked here rather than trusted from the queue. A job row
    that somehow exists without an approving decision is refused: the database
    CHECK constraint and this guard are deliberately independent, so a schema
    mistake alone cannot produce an unapproved run.
    """
    job = session.get(Job, job_id)
    if job is None:
        raise JobRefused(f"job {job_id} does not exist")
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

    job.status = JobStatus.RUNNING
    experiment.status = ExperimentStatus.QUANTUM_RUNNING
    session.flush()

    try:
        measurement = run_maxcut_candidate(
            problem,
            depth=int(candidate_spec.get("depth", 0)),
            shots=int(candidate_spec.get("shots", 1024)),
            seed=int(candidate_spec.get("seed", 0)),
            backend=str(candidate_spec.get("backend", "aer_simulator")),
        )
    except Exception as exc:
        job.status = JobStatus.FAILED
        job.error = f"{type(exc).__name__}: {exc}"
        experiment.status = ExperimentStatus.FAILED
        session.commit()
        raise

    result = measurement.as_dict()
    job.result = result
    job.status = JobStatus.SUCCEEDED

    # The baseline the decision was made against, so the comparison uses the same
    # numbers the approval was based on rather than a fresh recomputation.
    baseline_job = session.execute(
        select(Job).where(
            Job.experiment_id == experiment.id, Job.type == JobType.CLASSICAL
        )
    ).scalar_one_or_none()
    baseline_result = (baseline_job.result if baseline_job else None) or {}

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

    return {
        "experiment_id": str(experiment.id),
        "job_id": str(job.id),
        "cut_value": result["cut_value"],
        "verdict": comparison.verdict.value,
        "content_hash": record.content_hash,
    }


__all__ = ["JobRefused", "environment_snapshot", "run_quantum_job"]
