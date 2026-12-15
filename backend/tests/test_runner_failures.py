from __future__ import annotations

import uuid
from types import SimpleNamespace

from app.models import ExperimentStatus, JobStatus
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
