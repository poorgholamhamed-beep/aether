from __future__ import annotations

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.services.optimizer_events import OptimizerEventPublisher, _event_key, validate_event
from app.api import optimizer_stream
from app.api.optimizer_stream import _check_ws_ticket
from app.core.config import settings
from app.schemas import ExperimentSpec
import jwt
from tests.conftest import requires_db


def valid_event():
    return {
        "version": "1.0", "run_id": str(uuid.uuid4()), "sequence": 1,
        "evaluation": 1, "expected_cut": 1.5, "approximation_ratio": 0.75,
        "shots": 100, "gamma": [0.1], "beta": [0.2],
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "event_type": "evaluation", "status": "RUNNING",
    }


def test_event_contract_accepts_full_valid_envelope():
    assert validate_event(valid_event())["sequence"] == 1


def test_optimizer_configuration_accepts_bounded_total_evaluation_budget():
    spec = ExperimentSpec.model_validate({
        "problem": {"problem_class": "maxcut", "n_nodes": 3, "edges": [[0, 1, 1.0], [1, 2, 1.0]]},
        "candidate": {"depth": 1, "shots": 4096, "optimizer": {"algorithm": "coordinate_pattern_search_v1", "max_evaluations": 12, "initial_step": 0.25}},
    })
    assert spec.candidate["optimizer"]["max_evaluations"] == 12


@pytest.mark.parametrize("candidate", [
    {"depth": 1, "optimizer": {"max_evaluations": 2}},
    {"depth": 1, "optimizer": {"max_evaluations": 13}},
    {"depth": 1, "optimizer": {"algorithm": "unknown"}},
    {"depth": 1, "optimizer": {"initial_step": 2.0}},
    {"depth": 0, "optimizer": {}},
])
def test_optimizer_configuration_rejects_unbounded_or_invalid_choices(candidate):
    candidate.setdefault("shots", 1024)
    with pytest.raises(ValidationError):
        ExperimentSpec.model_validate({
            "problem": {"problem_class": "maxcut", "n_nodes": 3, "edges": [[0, 1, 1.0]]},
            "candidate": candidate,
        })


@pytest.mark.parametrize("event_type,status", [
    ("run_started", "RUNNING"),
    ("evaluation_started", "RUNNING"),
    ("run_completed", "SUCCEEDED"),
    ("run_failed", "FAILED"),
])
def test_status_events_have_no_measurements(event_type, status):
    event = valid_event()
    event.update(event_type=event_type, status=status, evaluation=None, expected_cut=None,
                 approximation_ratio=None, shots=None, gamma=None, beta=None)
    if event_type == "evaluation_started": event["evaluation"] = 3
    assert validate_event(event)["event_type"] == event_type


def test_evaluation_reservation_requires_number_and_no_measurement():
    event = valid_event()
    event.update(event_type="evaluation_started", evaluation=1, expected_cut=None,
                 approximation_ratio=None, shots=None, gamma=None, beta=None)
    assert validate_event(event)["evaluation"] == 1
    event["gamma"] = [0.1]
    with pytest.raises(ValueError, match="no measurements"):
        validate_event(event)


def test_retry_evaluation_offset_uses_durable_reservations_and_legacy_results(monkeypatch):
    from app.services import optimizer_events

    attempt = uuid.uuid4()
    rows = [
        (f"{uuid.uuid4()}:evaluation_started:4", {"event_type": "evaluation_started", "evaluation": 4}),
        (f"{uuid.uuid4()}:evaluation:5", {"event_type": "evaluation", "evaluation": 5}),
        (f"{attempt}:evaluation_started:9", {"event_type": "evaluation_started", "evaluation": 9}),
    ]

    class Result:
        def all(self): return rows

    class FakeSession:
        def execute(self, _statement): return Result()
        def rollback(self): pass
        def close(self): pass

    monkeypatch.setattr(optimizer_events, "bind_tenant", lambda *_: None)
    publisher = OptimizerEventPublisher(uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), attempt_id=attempt,
                                        session_factory=FakeSession)
    assert publisher.prior_evaluations() == 5


@pytest.mark.parametrize("change", [
    {"sequence": 0}, {"sequence": True}, {"expected_cut": float("nan")},
    {"approximation_ratio": float("inf")}, {"gamma": [float("nan")]},
    {"beta": ["bad"]}, {"event_type": "other"}, {"status": "QUEUED"},
    {"timestamp": "2026-12-16T12:00:00"}, {"shots": -1}, {"shots": 0},
    {"evaluation": 0}, {"gamma": [0.1, 0.2]},
])
def test_event_contract_rejects_invalid_fields(change):
    event = valid_event(); event.update(change)
    with pytest.raises(ValueError):
        validate_event(event)


def test_ticket_scope_binds_job_tenant_and_type():
    job_id = uuid.uuid4()
    claims = {"type": "optimizer_stream", "sub": str(uuid.uuid4()), "tenant_id": str(uuid.uuid4()), "experiment_id": str(uuid.uuid4()), "job_id": str(job_id)}
    token = jwt.encode(claims, settings.jwt_secret, algorithm=settings.jwt_algorithm)
    assert _check_ws_ticket(token, job_id)["job_id"] == str(job_id)
    with pytest.raises(ValueError):
        _check_ws_ticket(token, uuid.uuid4())
    claims["type"] = "access"
    token = jwt.encode(claims, settings.jwt_secret, algorithm=settings.jwt_algorithm)
    with pytest.raises(ValueError):
        _check_ws_ticket(token, job_id)


def test_idempotency_key_is_stable_for_retry_and_distinct_across_attempts():
    first_attempt, retry_attempt = uuid.uuid4(), uuid.uuid4()
    first = _event_key(first_attempt, "evaluation", 2)
    assert _event_key(first_attempt, "evaluation", 2) == first
    assert _event_key(retry_attempt, "evaluation", 2) != first
    assert _event_key(first_attempt, "evaluation", 3) != first


def test_job_ownership_query_is_tenant_and_quantum_scoped(monkeypatch):
    tenant_id, experiment_id, job_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    monkeypatch.setattr(optimizer_stream, "bind_tenant", lambda *_: None)

    class Result:
        def __init__(self, value): self.value = value
        def scalar_one_or_none(self): return self.value

    class FakeSession:
        def __init__(self): self.statements = []
        def execute(self, statement):
            self.statements.append(statement)
            return Result(experiment_id if len(self.statements) == 1 else None)

    session = FakeSession()
    with pytest.raises(optimizer_stream.HTTPException) as exc:
        optimizer_stream._owned_job(session, experiment_id, job_id, SimpleNamespace(tenant_id=tenant_id))
    assert exc.value.status_code == 404
    compiled = session.statements[1].compile()
    assert "jobs.type" in str(compiled)
    assert "jobs.tenant_id" in str(compiled)
    assert "quantum" in compiled.params.values()


def test_history_returns_nearest_older_page_in_chronological_order(monkeypatch):
    tenant_id, experiment_id, job_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    monkeypatch.setattr(optimizer_stream, "bind_tenant", lambda *_: None)
    rows = [SimpleNamespace(sequence=n, payload={"sequence": n}) for n in (10, 9, 8)]

    class Result:
        def __init__(self, value=None, values=None): self.value, self.values = value, values
        def scalar_one_or_none(self): return self.value
        def scalars(self): return self
        def all(self): return self.values

    class FakeSession:
        def __init__(self): self.statements = []
        def execute(self, statement):
            self.statements.append(statement)
            if len(self.statements) == 1: return Result(experiment_id)
            if len(self.statements) == 2: return Result(SimpleNamespace(id=job_id))
            return Result(values=rows)

    session = FakeSession()
    result = optimizer_stream.event_history(
        experiment_id, job_id, after_sequence=0, before_sequence=11, limit=2,
        principal=SimpleNamespace(tenant_id=tenant_id), session=session,
    )
    assert result["events"] == [{"sequence": 9}, {"sequence": 10}]
    assert result["next_before_sequence"] == 9
    assert "DESC" in str(session.statements[2])


@requires_db
def test_event_remains_in_history_when_redis_pubsub_is_unavailable(
    client, register, monkeypatch
):
    """The publisher commits to PostgreSQL before best-effort Redis fan-out."""
    from app import worker
    from app.api import experiments
    from app.core.security import decode_token

    account = register()
    monkeypatch.setattr(experiments.settings, "run_jobs_inline", False)
    monkeypatch.setattr(worker, "enqueue", lambda *_args, **_kwargs: "compose-test-rq-id")
    specification = {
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
            "optimizer": {
                "algorithm": "coordinate_pattern_search_v1",
                "max_evaluations": 4,
                "initial_step": 0.25,
            },
            "cost_estimate": {"value": 0.0, "provenance": "estimated"},
            "runtime_estimate": {"value": 0.5, "provenance": "estimated"},
            "quality_estimate": {
                "value": 1.02,
                "provenance": "estimated",
                "ci95": [1.01, 1.03],
            },
        },
    }
    headers = account["headers"]
    created = client.post(
        "/api/v1/experiments",
        json={"name": "redis-loss-event-persistence", "specification": specification},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    experiment_id = created.json()["id"]
    submitted = client.post(
        f"/api/v1/experiments/{experiment_id}/submit", headers=headers
    )
    assert submitted.status_code == 200, submitted.text
    job_id = submitted.json()["job_id"]
    assert job_id is not None
    tenant_id = decode_token(account["tokens"]["access_token"])["tenant_id"]

    class RedisUnavailable:
        def publish(self, *_args, **_kwargs):
            raise ConnectionError("simulated Redis Pub/Sub outage")

    publisher = OptimizerEventPublisher(
        job_id, experiment_id, tenant_id, redis_client=RedisUnavailable()
    )
    event = publisher.publish("run_started", status="RUNNING")
    assert event["sequence"] == 1

    history = client.get(
        f"/api/v1/experiments/{experiment_id}/jobs/{job_id}/events?after_sequence=0",
        headers=headers,
    )
    assert history.status_code == 200, history.text
    assert history.json()["events"] == [event]
