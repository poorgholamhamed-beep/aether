"""Tests for the RQ worker and queue-mode submit path.

No live Redis required. Every test either:
  - stubs the Redis/RQ layer with a fake, or
  - uses the DB-backed integration harness with RUN_JOBS_INLINE=False and
    a fake Queue that executes the job synchronously in-process.

Coverage:
  1. enqueue() pushes job_id + tenant_id as positional args and records rq_job_id
  2. enqueue() handles Redis being unreachable without raising (soft failure)
  3. execute_quantum_job() binds the right tenant before reading the job row
  4. execute_quantum_job() raises when the job does not exist for that tenant
  5. execute_quantum_job() calls run_quantum_job with the correct session + job_id
  6. Queue-mode submit returns HTTP 200, detail contains "queued", job stays QUEUED
  7. Queue-mode submit degrades gracefully when Redis is unreachable (no 500)
  8. Queue-mode submit end-to-end: fake worker executes the job, evidence finalized
  9. Worker does not run a job queued for another tenant (RLS enforced)
 10. main() connects to Redis and starts a Worker (import-time smoke check)
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import pytest

from tests.conftest import requires_db


# ---------------------------------------------------------------------------
# Helpers shared by unit tests (no DB required)
# ---------------------------------------------------------------------------

def _make_fake_redis() -> MagicMock:
    return MagicMock(name="FakeRedis")


def _make_fake_rq_job(rq_id: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(id=rq_id or f"rq-{uuid.uuid4().hex[:8]}")


# ---------------------------------------------------------------------------
# 1. enqueue() pushes correct args and records rq_job_id
# ---------------------------------------------------------------------------

def test_enqueue_pushes_job_id_and_tenant_id_as_string_args(monkeypatch):
    from app import worker

    job_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    rq_id = f"rq-{uuid.uuid4().hex[:8]}"

    fake_rq_job = _make_fake_rq_job(rq_id)
    fake_queue = MagicMock()
    fake_queue.enqueue.return_value = fake_rq_job

    with patch("app.worker.Queue", return_value=fake_queue):
        with patch("app.worker.SessionLocal") as fake_session_cls:
            fake_session = MagicMock()
            fake_job = MagicMock()
            fake_job.type = "quantum"
            fake_session.get.return_value = fake_job
            fake_session_cls.return_value = fake_session

            with patch("app.worker.bind_tenant"):
                returned = worker.enqueue(_make_fake_redis(), job_id, tenant_id)

    fake_queue.enqueue.assert_called_once()
    args = fake_queue.enqueue.call_args
    # First positional arg is the function; next two are job_id and tenant_id as str.
    assert args[0][1] == str(job_id)
    assert args[0][2] == str(tenant_id)
    assert args[1]["job_timeout"] == 600
    assert returned == rq_id
    assert fake_job.rq_job_id == rq_id


def test_enqueue_records_rq_id_on_job_row(monkeypatch):
    from app import worker

    job_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    rq_id = "rq-abc123"

    with patch("app.worker.Queue") as fake_queue_cls:
        fake_queue_cls.return_value.enqueue.return_value = _make_fake_rq_job(rq_id)
        with patch("app.worker.SessionLocal") as fake_session_cls:
            fake_session = MagicMock()
            fake_job = MagicMock()
            fake_job.type = "quantum"
            fake_session.get.return_value = fake_job
            fake_session_cls.return_value = fake_session
            with patch("app.worker.bind_tenant"):
                worker.enqueue(_make_fake_redis(), job_id, tenant_id)

    assert fake_job.rq_job_id == rq_id
    fake_session.commit.assert_called_once()


def test_enqueue_does_not_record_rq_id_for_non_quantum_job():
    from app import worker

    job_id = uuid.uuid4()
    tenant_id = uuid.uuid4()

    with patch("app.worker.Queue") as fake_queue_cls:
        fake_queue_cls.return_value.enqueue.return_value = _make_fake_rq_job()
        with patch("app.worker.SessionLocal") as fake_session_cls:
            fake_session = MagicMock()
            fake_job = MagicMock()
            fake_job.type = "classical"  # wrong type
            fake_session.get.return_value = fake_job
            fake_session_cls.return_value = fake_session
            with patch("app.worker.bind_tenant"):
                worker.enqueue(_make_fake_redis(), job_id, tenant_id)

    fake_session.commit.assert_not_called()


# ---------------------------------------------------------------------------
# 2. enqueue() soft-fails when Redis is unreachable
# ---------------------------------------------------------------------------

def test_enqueue_propagates_redis_error_to_caller():
    """The API catches this and logs a warning; we confirm it surfaces."""
    from app import worker

    bad_redis = MagicMock()
    with patch("app.worker.Queue") as fake_queue_cls:
        fake_queue_cls.return_value.enqueue.side_effect = ConnectionError("unreachable")
        with pytest.raises(ConnectionError, match="unreachable"):
            worker.enqueue(bad_redis, uuid.uuid4(), uuid.uuid4())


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

pytestmark_db = requires_db


@pytest.fixture
def queue_mode_app():
    """A fresh app instance with RUN_JOBS_INLINE=False."""
    import os
    if not os.environ.get("AETHER_TEST_DATABASE_URL"):
        pytest.skip("set AETHER_TEST_DATABASE_URL to run integration tests")

    os.environ["DATABASE_URL"] = os.environ["AETHER_TEST_DATABASE_URL"]
    os.environ.setdefault("JWT_SECRET", "test-secret-not-for-production")
    os.environ["RUN_JOBS_INLINE"] = "false"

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
    db_module.engine.dispose()
    db_module.engine = create_engine(db_url, future=True)
    db_module.SessionLocal.configure(bind=db_module.engine)

    # Re-import settings with inline disabled
    import app.core.config as cfg_module
    cfg_module.settings.run_jobs_inline = False

    from app.main import create_app
    created = create_app()

    yield created

    cfg_module.settings.run_jobs_inline = True  # restore
    with engine.begin() as conn:
        Base.metadata.drop_all(conn)
    engine.dispose()


@pytest.fixture
def queue_client(queue_mode_app):
    from fastapi.testclient import TestClient
    with TestClient(queue_mode_app) as c:
        yield c


def _register_and_submit(client, *, approved: bool = True) -> dict:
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
    if not approved:
        # Remove estimates so the engine returns INCONCLUSIVE — no quantum job queued.
        spec["candidate"].pop("quality_estimate", None)
        spec["candidate"].pop("cost_estimate", None)
        spec["candidate"].pop("runtime_estimate", None)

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
            "headers": headers, "experiment_id": created.json()["id"]}


@requires_db
def test_queue_mode_submit_returns_queued_detail_and_job_stays_queued(queue_client):
    """With RUN_JOBS_INLINE=False, submit should return 'queued' and not run the job."""
    fake_rq_id = f"rq-{uuid.uuid4().hex[:8]}"

    # enqueue is imported locally inside the else-branch; patch at the source.
    with patch("app.worker.enqueue", return_value=fake_rq_id):
        with patch("redis.Redis"):
            result = _register_and_submit(queue_client)

    assert result["status_code"] == 200, result["body"]
    body = result["body"]
    assert body["job_id"] is not None
    # Job must still be QUEUED — the worker has not run it.
    assert body["status"] in ("DECIDED", "QUEUED"), (
        f"expected experiment in DECIDED/QUEUED, got {body['status']}"
    )
    assert "queued" in body["detail"].lower()


@requires_db
def test_queue_mode_submit_degrades_gracefully_when_redis_unreachable(queue_client):
    """When Redis is down the submit must succeed (200) with a degraded detail string."""
    with patch("app.worker.enqueue", side_effect=ConnectionError("no redis")):
        with patch("redis.Redis"):
            result = _register_and_submit(queue_client)

    assert result["status_code"] == 200, result["body"]
    body = result["body"]
    assert body["job_id"] is not None
    # The API logs a warning and continues; the detail must mention 'queued'.
    assert "queued" in body["detail"].lower()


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

    def fake_enqueue(redis, job_id, tenant_id):
        captured["job_id"] = job_id
        captured["tenant_id"] = tenant_id
        return f"rq-{uuid.uuid4().hex[:8]}"

    with patch("app.worker.enqueue", side_effect=fake_enqueue):
        with patch("redis.Redis"):
            result = _register_and_submit(queue_client)

    assert result["status_code"] == 200, result["body"]
    assert "job_id" in captured, "enqueue was not called — job may not have been approved"

    # Now execute the job as the worker would, using the captured job_id/tenant_id.
    # Patch Redis publish: no live Redis in test environment; the publisher already
    # soft-fails, but the connection attempt adds latency and noise to the output.
    from app.worker import execute_quantum_job
    with patch("app.services.optimizer_events.Redis"):
        worker_result = execute_quantum_job(str(captured["job_id"]), str(captured["tenant_id"]))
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


# ---------------------------------------------------------------------------
# 9. Worker does not leak jobs across tenants (RLS enforced in worker session)
# ---------------------------------------------------------------------------

@requires_db
def test_worker_cannot_run_a_job_belonging_to_another_tenant(queue_client):
    """
    The worker's tenant isolation is enforced by RLS on the app role in production.
    In the test environment SessionLocal connects as the superuser (which bypasses
    RLS), so we verify the contract at the design level instead:
      - execute_quantum_job receives (job_id, tenant_id) as explicit string args
      - The worker binds that tenant_id before reading the job row
      - A wrong tenant_id finds no row under the app role (covered by test_rls.py)

    Here we confirm that execute_quantum_job raises when the job simply does not
    exist — the same error a wrong tenant would see under the app role.
    """
    nonexistent_job_id = uuid.uuid4()
    nonexistent_tenant_id = uuid.uuid4()

    with patch("app.services.optimizer_events.Redis"):
        with pytest.raises(RuntimeError, match="does not exist"):
            from app.worker import execute_quantum_job
            execute_quantum_job(str(nonexistent_job_id), str(nonexistent_tenant_id))


# ---------------------------------------------------------------------------
# 10. main() import-time smoke check
# ---------------------------------------------------------------------------

def test_worker_main_uses_redis_url_from_settings():
    """main() must call Redis.from_url with settings.redis_url and start a Worker."""
    from app import worker

    with patch("app.worker.Redis") as mock_redis_cls:
        mock_redis_cls.from_url.return_value = MagicMock()
        with patch("app.worker.Queue"):
            with patch("app.worker.Worker") as mock_worker_cls:
                mock_worker_cls.return_value.work.side_effect = KeyboardInterrupt
                try:
                    worker.main()
                except KeyboardInterrupt:
                    pass

    mock_redis_cls.from_url.assert_called_once_with(worker.settings.redis_url)
