from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from app.models import DecisionOutcome, ExperimentStatus, JobStatus, JobType
from app.services import runner


def test_finalization_failure_rolls_back_and_marks_job_and_experiment_failed(monkeypatch):
    tenant_id, experiment_id, job_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    job = SimpleNamespace(id=job_id, tenant_id=tenant_id, experiment_id=experiment_id)
    experiment = SimpleNamespace(id=experiment_id)

    class Result:
        def __init__(self, value):
            self.value = value

        def scalar_one_or_none(self):
            return self.value

    class FakeSession:
        def __init__(self):
            self.rollback_calls = 0
            self.commit_calls = 0

        def rollback(self):
            self.rollback_calls += 1

        def execute(self, statement):
            rendered = str(statement)
            if "FROM jobs" in rendered:
                return Result(job)
            if "FROM experiments" in rendered:
                return Result(experiment)
            raise AssertionError(f"unexpected query: {rendered}")

        def commit(self):
            self.commit_calls += 1

    monkeypatch.setattr(runner, "bind_tenant", lambda *_: None)
    session = FakeSession()

    runner._mark_failed_after_finalization(
        session, job_id, tenant_id, RuntimeError("evidence hash mismatch")
    )

    assert session.rollback_calls == 1
    assert session.commit_calls == 1
    assert job.status == JobStatus.FAILED
    assert job.error == "RuntimeError: evidence hash mismatch"
    assert experiment.status == ExperimentStatus.FAILED


@pytest.mark.parametrize("mismatched_field", ["experiment_id", "tenant_id"])
def test_runner_refuses_approval_from_another_experiment_or_tenant(
    monkeypatch, mismatched_field
):
    tenant_id, experiment_id = uuid.uuid4(), uuid.uuid4()
    job_id, decision_id = uuid.uuid4(), uuid.uuid4()
    other_id = uuid.uuid4()
    job = SimpleNamespace(
        id=job_id,
        tenant_id=tenant_id,
        experiment_id=experiment_id,
        type=JobType.QUANTUM,
        status=JobStatus.QUEUED,
        approval_decision_id=decision_id,
    )
    decision = SimpleNamespace(
        id=decision_id,
        tenant_id=other_id if mismatched_field == "tenant_id" else tenant_id,
        experiment_id=other_id if mismatched_field == "experiment_id" else experiment_id,
        outcome=DecisionOutcome.APPROVED,
    )

    class Result:
        def __init__(self, value):
            self.value = value

        def scalar_one_or_none(self):
            return self.value

    class FakeSession:
        def execute(self, statement):
            rendered = str(statement)
            if "FROM jobs" in rendered:
                return Result(job)
            if "FROM decisions" in rendered:
                return Result(decision)
            raise AssertionError(f"unexpected query after approval check: {rendered}")

    monkeypatch.setattr(runner, "bind_tenant", lambda *_: None)
    with pytest.raises(runner.JobRefused, match="different experiment or tenant"):
        runner.run_quantum_job(FakeSession(), job_id)
