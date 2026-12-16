"""Tests for the RQ worker and queue-mode submit path.

No live Redis required. Every test either:
  - stubs the Redis/RQ layer with a fake, or
  - uses the DB-backed integration harness with RUN_JOBS_INLINE=False and
    a fake Queue whose captured callable is invoked in-process (not over Redis).

Coverage:
  1. enqueue() pushes job_id + tenant_id as positional args and records rq_job_id
  2. enqueue() surfaces Redis errors to the API boundary
  3. execute_quantum_job() binds the right tenant before reading the job row
  4. execute_quantum_job() raises when the job does not exist for that tenant
  5. execute_quantum_job() calls run_quantum_job with the correct session + job_id
  6. duplicate dispatch reuses an active RQ job
  7. Queue-mode submit returns HTTP 200 and the database job stays QUEUED
  8. Redis outage is explicit and the approved job remains retryable
  9. fake-queue dispatch invokes the worker entry point and finalizes evidence
 10. main() connects to Redis and starts a Worker
"""

from __future__ import annotations

import os
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rq.exceptions import NoSuchJobError
from rq.job import JobStatus as RQJobStatus

from tests.conftest import requires_db


# ---------------------------------------------------------------------------
# Helpers shared by unit tests (no DB required)
# ---------------------------------------------------------------------------

def _make_fake_redis() -> MagicMock:
    return MagicMock(name="FakeRedis")


def _make_fake_rq_job(rq_id: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(id=rq_id or f"rq-{uuid.uuid4().hex[:8]}")


def _fake_quantum_job(job_id: uuid.UUID, tenant_id: uuid.UUID) -> MagicMock:
    job = MagicMock()
    job.id = job_id
    job.tenant_id = tenant_id
    job.type = "quantum"
    job.status = "QUEUED"
    job.rq_job_id = None
    return job


# ---------------------------------------------------------------------------
# 1. enqueue() pushes correct args and records rq_job_id
# ---------------------------------------------------------------------------

def test_enqueue_pushes_job_id_and_tenant_id_as_string_args():
    from app import worker

    job_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    rq_id = f"aether-quantum-{job_id.hex}"

    fake_rq_job = _make_fake_rq_job(rq_id)
    fake_queue = MagicMock()
    fake_queue.enqueue.return_value = fake_rq_job

    with patch("app.worker.Queue", return_value=fake_queue):
        with patch("app.worker.SessionLocal") as fake_session_cls:
            fake_session = MagicMock()
            fake_job = _fake_quantum_job(job_id, tenant_id)
            fake_session.get.return_value = fake_job
            fake_session_cls.return_value = fake_session

            with patch("app.worker.bind_tenant"):
                with patch("app.worker.RQJob.fetch", side_effect=NoSuchJobError("missing")):
                    returned = worker.enqueue(_make_fake_redis(), job_id, tenant_id)

    fake_queue.enqueue.assert_called_once()
    args = fake_queue.enqueue.call_args
    # First positional arg is the function; next two are job_id and tenant_id as str.
    assert args[0][1] == str(job_id)
    assert args[0][2] == str(tenant_id)
    assert args[1]["job_timeout"] == 600
    assert args[1]["job_id"] == f"aether-quantum-{job_id.hex}"
    assert returned == rq_id
    assert fake_job.rq_job_id == rq_id


def test_enqueue_records_rq_id_on_job_row(monkeypatch):
    from app import worker

    job_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    rq_id = f"aether-quantum-{job_id.hex}"

    with patch("app.worker.SessionLocal") as fake_session_cls:
        fake_session = MagicMock()
        fake_job = _fake_quantum_job(job_id, tenant_id)
        fake_session.get.return_value = fake_job
        fake_session_cls.return_value = fake_session
        with patch("app.worker.Queue") as fake_queue_cls:
            def assert_dispatch_id_precommitted(*args, **kwargs):
                assert fake_session.commit.call_count == 1
                return _make_fake_rq_job(rq_id)

            fake_queue_cls.return_value.enqueue.side_effect = assert_dispatch_id_precommitted
            with patch("app.worker.bind_tenant"):
                with patch("app.worker.RQJob.fetch", side_effect=NoSuchJobError("missing")):
                    worker.enqueue(_make_fake_redis(), job_id, tenant_id)

    assert fake_job.rq_job_id == rq_id
    fake_session.commit.assert_called_once()


def test_enqueue_does_not_record_rq_id_for_non_quantum_job():
    from app import worker

    job_id = uuid.uuid4()
    tenant_id = uuid.uuid4()

    with patch("app.worker.Queue") as fake_queue_cls:
        with patch("app.worker.SessionLocal") as fake_session_cls:
            fake_session = MagicMock()
            fake_job = _fake_quantum_job(job_id, tenant_id)
            fake_job.type = "classical"
            fake_session.get.return_value = fake_job
            fake_session_cls.return_value = fake_session
            with patch("app.worker.bind_tenant"):
                with pytest.raises(RuntimeError, match="not a quantum job"):
                    worker.enqueue(_make_fake_redis(), job_id, tenant_id)

    fake_queue_cls.assert_not_called()
    fake_session.commit.assert_not_called()


# ---------------------------------------------------------------------------
# 2. enqueue() propagates Redis failures to the API boundary
# ---------------------------------------------------------------------------

def test_enqueue_propagates_redis_error_to_caller():
    """The API catches this and logs a warning; we confirm it surfaces."""
    from app import worker

    bad_redis = MagicMock()
    job_id, tenant_id = uuid.uuid4(), uuid.uuid4()
    with patch("app.worker.SessionLocal") as fake_session_cls:
        fake_session = MagicMock()
        fake_job = _fake_quantum_job(job_id, tenant_id)
        fake_session.get.return_value = fake_job
        fake_session_cls.return_value = fake_session
        with patch("app.worker.bind_tenant"):
            with patch("app.worker.Queue") as fake_queue_cls:
                fake_queue_cls.return_value.enqueue.side_effect = ConnectionError("unreachable")
                with patch("app.worker.RQJob.fetch", side_effect=NoSuchJobError("missing")):
                    with pytest.raises(ConnectionError, match="unreachable"):
                        worker.enqueue(bad_redis, job_id, tenant_id)

    assert fake_session.commit.call_count == 1
    assert fake_job.rq_job_id == f"aether-quantum-{job_id.hex}"


def test_enqueue_reuses_active_rq_job_instead_of_creating_a_duplicate():
    from app import worker

    job_id, tenant_id = uuid.uuid4(), uuid.uuid4()
    rq_id = f"aether-quantum-{job_id.hex}"
    existing = SimpleNamespace(
        args=(str(job_id), str(tenant_id)),
        get_status=lambda refresh=True: RQJobStatus.QUEUED,
    )
    with patch("app.worker.SessionLocal") as fake_session_cls:
        session = MagicMock()
        job = _fake_quantum_job(job_id, tenant_id)
        session.get.return_value = job
        fake_session_cls.return_value = session
        with patch("app.worker.bind_tenant"):
            with patch("app.worker.RQJob.fetch", return_value=existing):
                with patch("app.worker.Queue") as fake_queue_cls:
                    returned = worker.enqueue(_make_fake_redis(), job_id, tenant_id)

    assert returned == rq_id
    fake_queue_cls.return_value.enqueue.assert_not_called()
    assert job.rq_job_id == rq_id
    session.commit.assert_called_once()


def test_enqueue_refuses_to_repeat_a_terminal_rq_job():
    from app import worker

    job_id, tenant_id = uuid.uuid4(), uuid.uuid4()
    rq_id = f"aether-quantum-{job_id.hex}"
    job = _fake_quantum_job(job_id, tenant_id)
    existing = SimpleNamespace(
        args=(str(job_id), str(tenant_id)),
        get_status=lambda refresh=True: RQJobStatus.FINISHED,
    )
    with patch("app.worker.SessionLocal") as fake_session_cls:
        fake_session_cls.return_value.get.return_value = job
        with patch("app.worker.bind_tenant"):
            with patch("app.worker.RQJob.fetch", return_value=existing):
                with patch("app.worker.Queue") as fake_queue_cls:
                    with pytest.raises(RuntimeError, match="manual reconciliation"):
                        worker.enqueue(_make_fake_redis(), job_id, tenant_id)

    fake_queue_cls.return_value.enqueue.assert_not_called()
    fake_session_cls.return_value.commit.assert_called_once()
    assert job.rq_job_id == rq_id


# ---------------------------------------------------------------------------
# 3–5. execute_quantum_job() — tenant binding, missing job, correct call
# ---------------------------------------------------------------------------

def test_execute_quantum_job_binds_tenant_before_reading_job():
    from app import worker

    job_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    call_order: list[str] = []

    with patch("app.worker.SessionLocal") as fake_session_cls:
        fake_session = MagicMock()
        fake_job = MagicMock()
        fake_session.get.return_value = fake_job
        fake_session_cls.return_value = fake_session

        def record_bind(session, tid):
            call_order.append("bind")

        with patch("app.worker.bind_tenant", side_effect=record_bind):
            with patch("app.worker.run_quantum_job", return_value={}):
                # Intercept get to record order
                original_get = fake_session.get
                def recording_get(*args, **kwargs):
                    call_order.append("get")
                    return fake_job
                fake_session.get = recording_get
                worker.execute_quantum_job(str(job_id), str(tenant_id))

    assert call_order == ["bind", "get"], (
        f"tenant must be bound before the job row is read; got {call_order}"
    )


def test_execute_quantum_job_raises_when_job_not_found():
    from app import worker

    with patch("app.worker.SessionLocal") as fake_session_cls:
        fake_session = MagicMock()
        fake_session.get.return_value = None  # job not found (wrong tenant or deleted)
        fake_session_cls.return_value = fake_session
        with patch("app.worker.bind_tenant"):
            with pytest.raises(RuntimeError, match="does not exist"):
                worker.execute_quantum_job(str(uuid.uuid4()), str(uuid.uuid4()))


def test_execute_quantum_job_calls_run_quantum_job_with_correct_args():
    from app import worker

    job_id = uuid.uuid4()
    tenant_id = uuid.uuid4()

    with patch("app.worker.SessionLocal") as fake_session_cls:
        fake_session = MagicMock()
        fake_job = MagicMock()
        fake_job.id = job_id
        fake_session.get.return_value = fake_job
        fake_session_cls.return_value = fake_session

        with patch("app.worker.bind_tenant"):
            with patch("app.worker.run_quantum_job", return_value={"ok": True}) as mock_run:
                result = worker.execute_quantum_job(str(job_id), str(tenant_id))

    mock_run.assert_called_once_with(fake_session, job_id)
    assert result == {"ok": True}


def test_execute_quantum_job_always_closes_session():
    from app import worker

    with patch("app.worker.SessionLocal") as fake_session_cls:
        fake_session = MagicMock()
        fake_session.get.side_effect = RuntimeError("db exploded")
        fake_session_cls.return_value = fake_session
        with patch("app.worker.bind_tenant"):
            with pytest.raises(RuntimeError, match="db exploded"):
                worker.execute_quantum_job(str(uuid.uuid4()), str(uuid.uuid4()))

    fake_session.close.assert_called_once()


# ---------------------------------------------------------------------------
# 6–7. Queue-mode submit via the API (DB required)
# ---------------------------------------------------------------------------

@pytest.fixture
def queue_mode_app(monkeypatch):
    """A fresh app instance with RUN_JOBS_INLINE=False."""
    if not os.environ.get("AETHER_TEST_DATABASE_URL"):
        pytest.skip("set AETHER_TEST_DATABASE_URL to run integration tests")

    monkeypatch.setenv("DATABASE_URL", os.environ["AETHER_TEST_DATABASE_URL"])
    monkeypatch.setenv("JWT_SECRET", os.environ.get("JWT_SECRET", "test-secret-not-for-production"))
    monkeypatch.setenv("RUN_JOBS_INLINE", "false")

    from sqlalchemy import create_engine
    from app.models import Base
    from tests.db_bootstrap import (
        apply_constraints,
        apply_policies,
        apply_vector_schema,
        try_enable_vector,
    )

    db_url = os.environ["AETHER_TEST_DATABASE_URL"]
    engine = create_engine(db_url, future=True)
    try_enable_vector(engine)
    with engine.begin() as conn:
        Base.metadata.drop_all(conn)
        Base.metadata.create_all(conn)
    apply_vector_schema(engine)
    apply_policies(engine)
    apply_constraints(engine)

    import app.core.database as db_module
    previous_engine = db_module.engine
    previous_bind = db_module.SessionLocal.kw["bind"]
    db_module.engine = create_engine(db_url, future=True)
    db_module.SessionLocal.configure(bind=db_module.engine)

    # Re-import settings with inline disabled
    import app.core.config as cfg_module
    monkeypatch.setattr(cfg_module.settings, "run_jobs_inline", False)

    from app.main import create_app
    created = create_app()

    yield created

    with engine.begin() as conn:
        Base.metadata.drop_all(conn)
    engine.dispose()
    db_module.engine.dispose()
    db_module.engine = previous_engine
    db_module.SessionLocal.configure(bind=previous_bind)


@pytest.fixture
def queue_client(queue_mode_app):
    from fastapi.testclient import TestClient
    with TestClient(queue_mode_app) as c:
        yield c


def _register_and_submit(client) -> dict:
    """Register, create an experiment, submit it, return the response body."""
    email = f"worker-{uuid.uuid4().hex[:10]}@example.com"
    reg = client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": "hunter2hunter2", "tenant_name": f"t-{uuid.uuid4().hex[:6]}"},
    )
    assert reg.status_code == 201
    headers = {"Authorization": f"Bearer {reg.json()['access_token']}"}

    # Use the same approvable spec shape as the existing API tests.
    spec = {
        "problem": {
            "problem_class": "maxcut",
            "n_nodes": 5,
            "edges": [[0, 1, 1.0], [1, 2, 1.0], [2, 3, 1.0], [3, 4, 1.0], [4, 0, 1.0]],
        },
        "candidate": {
            "qubits": 5,
            "depth": 2,
            "shots": 512,
            "backend": "aer_simulator",
            "seed": 11,
            "cost_estimate": {"value": 0.0, "provenance": "estimated"},
            "runtime_estimate": {"value": 0.5, "provenance": "estimated"},
            "quality_estimate": {"value": 1.02, "provenance": "estimated", "ci95": [1.01, 1.03]},
        },
    }
    created = client.post(
        "/api/v1/experiments",
        json={"name": "worker-queue-test", "specification": spec},
        headers=headers,
    )
    assert created.status_code == 201, created.text

    submitted = client.post(
        f"/api/v1/experiments/{created.json()['id']}/submit",
        headers=headers,
    )
    return {"body": submitted.json(), "status_code": submitted.status_code,
            "headers": headers, "experiment_id": created.json()["id"],
            "job_id": submitted.json().get("job_id")}


@requires_db
def test_queue_mode_submit_returns_queued_detail_and_job_stays_queued(queue_client):
    """With RUN_JOBS_INLINE=False, submit should return 'queued' and not run the job."""
    fake_rq_id = "test-rq-id"
    with patch("app.worker.enqueue", return_value=fake_rq_id):
        with patch("redis.Redis"):
            result = _register_and_submit(queue_client)

    assert result["status_code"] == 200, result["body"]
    body = result["body"]
    assert body["job_id"] is not None
    assert body["status"] == "DECIDED"  # experiment status, not the Job status
    assert "queued" in body["detail"].lower()
    jobs = queue_client.get(
        f"/api/v1/experiments/{result['experiment_id']}/jobs", headers=result["headers"]
    )
    assert jobs.status_code == 200, jobs.text
    quantum_job = next(row for row in jobs.json() if row["id"] == body["job_id"])
    assert quantum_job["status"] == "QUEUED"


@requires_db
def test_queue_mode_submit_degrades_gracefully_when_redis_unreachable(queue_client):
    """When Redis is down the submit must succeed (200) with a degraded detail string."""
    with patch("app.worker.enqueue", side_effect=ConnectionError("no redis")):
        with patch("redis.Redis"):
            result = _register_and_submit(queue_client)

    assert result["status_code"] == 200, result["body"]
    body = result["body"]
    assert body["job_id"] is not None
    assert "delivery unconfirmed" in body["detail"].lower()
    jobs = queue_client.get(
        f"/api/v1/experiments/{result['experiment_id']}/jobs", headers=result["headers"]
    )
    assert jobs.status_code == 200, jobs.text
    quantum_job = next(row for row in jobs.json() if row["id"] == body["job_id"])
    assert quantum_job["status"] == "QUEUED"


@requires_db
def test_queue_mode_can_retry_dispatch_after_redis_recovers(queue_client):
    with patch("app.worker.enqueue", side_effect=ConnectionError("no redis")):
        with patch("redis.Redis"):
            submitted = _register_and_submit(queue_client)

    assert submitted["job_id"]
    retry_path = (
        f"/api/v1/experiments/{submitted['experiment_id']}/jobs/"
        f"{submitted['job_id']}/retry"
    )
    retry_rq_id = f"aether-quantum-{uuid.UUID(submitted['job_id']).hex}"
    with patch("app.worker.enqueue", return_value=retry_rq_id) as mock_enqueue:
        with patch("app.api.experiments.Redis") as redis_cls:
            retried = queue_client.post(retry_path, headers=submitted["headers"])

    assert retried.status_code == 200, retried.text
    assert retried.json()["job_id"] == submitted["job_id"]
    assert "delivery confirmed" in retried.json()["detail"].lower()
    mock_enqueue.assert_called_once()
    jobs = queue_client.get(
        f"/api/v1/experiments/{submitted['experiment_id']}/jobs",
        headers=submitted["headers"],
    )
    quantum_job = next(row for row in jobs.json() if row["id"] == submitted["job_id"])
    assert quantum_job["status"] == "QUEUED"


# ---------------------------------------------------------------------------
# 8. End-to-end: fake worker executes the queued job in-process
# ---------------------------------------------------------------------------

@requires_db
def test_queue_mode_end_to_end_job_executes_and_finalizes(queue_client):
    """
    Simulate the full queue path without a live Redis:
      submit (queue mode) → capture job_id + tenant_id from enqueue() args
      → call execute_quantum_job() directly in-process
      → verify experiment is FINALIZED and evidence exists.
    """
    captured: dict = {}

    def capture_enqueue(function, *args, **kwargs):
        captured.update(function=function, args=args, kwargs=kwargs)
        return _make_fake_rq_job(kwargs["job_id"])

    fake_redis = MagicMock(name="FakeRedis")
    fake_queue = MagicMock()
    fake_queue.enqueue.side_effect = capture_enqueue
    with patch("app.api.experiments.Redis") as redis_cls:
        redis_cls.from_url.return_value = fake_redis
        with patch("app.worker.Queue", return_value=fake_queue):
            with patch("app.worker.RQJob.fetch", side_effect=NoSuchJobError("missing")):
                result = _register_and_submit(queue_client)

    assert result["status_code"] == 200, result["body"]
    assert captured["args"][0] == result["job_id"]
    uuid.UUID(captured["args"][1])
    assert captured["kwargs"]["job_id"] == f"aether-quantum-{uuid.UUID(result['job_id']).hex}"
    assert captured["kwargs"]["job_timeout"] == 600

    # The fake queue captures the exact callable and serialized positional args.
    # Invoke that payload in-process; this still does not exercise Redis transport.
    with patch("app.services.optimizer_events.Redis"):
        worker_result = captured["function"](*captured["args"])
    assert worker_result is not None

    # Verify the experiment ended up FINALIZED.
    exp_resp = queue_client.get(
        f"/api/v1/experiments/{result['experiment_id']}",
        headers=result["headers"],
    )
    assert exp_resp.status_code == 200, exp_resp.text
    assert exp_resp.json()["status"] == "FINALIZED", (
        f"expected FINALIZED, got {exp_resp.json()['status']}"
    )

    # Verify evidence was written.
    ev_resp = queue_client.get(
        f"/api/v1/experiments/{result['experiment_id']}/evidence",
        headers=result["headers"],
    )
    assert ev_resp.status_code == 200, ev_resp.text
    records = ev_resp.json()
    assert len(records) == 1
    record = records[0]
    assert record["status"] == "FINALIZED"
    assert record["content_hash"] is not None

    retry_path = (
        f"/api/v1/experiments/{result['experiment_id']}/jobs/"
        f"{result['job_id']}/retry"
    )
    with patch("app.worker.enqueue") as mock_enqueue:
        retry = queue_client.post(retry_path, headers=result["headers"])
    assert retry.status_code == 409
    mock_enqueue.assert_not_called()


# ---------------------------------------------------------------------------
# 10. main() starts a worker with the configured Redis connection
# ---------------------------------------------------------------------------

def test_worker_main_uses_redis_url_from_settings():
    """main() must call Redis.from_url with settings.redis_url and start a Worker."""
    from app import worker

    with patch("app.worker.Redis") as mock_redis_cls:
        fake_redis = MagicMock()
        mock_redis_cls.from_url.return_value = fake_redis
        with patch("app.worker.Queue") as mock_queue_cls:
            fake_queue = MagicMock()
            mock_queue_cls.return_value = fake_queue
            with patch("app.worker.Worker") as mock_worker_cls:
                mock_worker_cls.return_value.work.side_effect = KeyboardInterrupt
                try:
                    worker.main()
                except KeyboardInterrupt:
                    pass

    mock_redis_cls.from_url.assert_called_once_with(worker.settings.redis_url)
    mock_queue_cls.assert_called_once_with(worker.QUEUE_NAME, connection=fake_redis)
    mock_worker_cls.assert_called_once_with([fake_queue], connection=fake_redis)
    mock_worker_cls.return_value.work.assert_called_once()
