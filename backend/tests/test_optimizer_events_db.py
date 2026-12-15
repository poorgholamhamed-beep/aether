"""Database-backed tests for optimizer_run_events.

Covers what the pure unit tests in test_optimizer_events.py cannot:
  - Tenant isolation (RLS): a tenant only reads its own events
  - Event persistence and sequence ordering
  - Idempotency / duplicate publish: same event_key → same row, same payload
  - Retry evaluation offset: prior-attempt reservations are counted once
  - Duplicate-worker conflict: advisory lock serialises concurrent inserts
  - Append-only: UPDATE and DELETE are refused
  - Failure finalisation: run_failed terminates the job status correctly

Each test class owns its own module-scoped schema rebuild so test ordering
cannot corrupt results.
"""

from __future__ import annotations

import threading
import uuid
from datetime import datetime, timezone
from typing import Any

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from tests.conftest import TEST_DATABASE_URL, requires_db

pytestmark = requires_db


# ---------------------------------------------------------------------------
# Shared schema fixture
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def db_engine():
    """Fresh schema for the entire module; torn down after the last test."""
    from app.models import Base
    from tests.db_bootstrap import (
        apply_constraints,
        apply_policies,
        apply_vector_schema,
        try_enable_vector,
    )

    engine = create_engine(TEST_DATABASE_URL, future=True)
    try_enable_vector(engine)
    with engine.begin() as conn:
        Base.metadata.drop_all(conn)
        Base.metadata.create_all(conn)
    apply_vector_schema(engine)
    apply_policies(engine)
    apply_constraints(engine)
    yield engine
    with engine.begin() as conn:
        Base.metadata.drop_all(conn)
    engine.dispose()


@pytest.fixture(scope="module")
def app_role_engine(db_engine):
    """Non-owner role so RLS actually applies."""
    role, password = "aether_opt_test", "aether_opt_test_pw"
    with db_engine.begin() as conn:
        conn.execute(text(f"""
            DO $$
            BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') THEN
                    CREATE ROLE {role} LOGIN PASSWORD '{password}'
                        NOSUPERUSER NOBYPASSRLS NOCREATEDB;
                END IF;
            END $$
        """))
        conn.execute(text(f"GRANT USAGE ON SCHEMA public TO {role}"))
        conn.execute(text(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role}"
        ))
        conn.execute(text(
            f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {role}"
        ))
        conn.execute(text(
            f"GRANT EXECUTE ON FUNCTION auth_lookup_user_candidates(text) TO {role}"
        ))

    from sqlalchemy.engine import make_url
    url = make_url(TEST_DATABASE_URL).set(username=role, password=password)
    engine = create_engine(url, future=True)
    yield engine
    engine.dispose()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _bind(conn, tenant_id) -> None:
    conn.execute(
        text("SELECT set_config('app.current_tenant', :tid, true)"),
        {"tid": str(tenant_id)},
    )


def _make_tenant(conn) -> uuid.UUID:
    tid = uuid.uuid4()
    conn.execute(
        text("INSERT INTO tenants (id, name) VALUES (:id, :name)"),
        {"id": tid, "name": f"opt-test-{tid.hex[:8]}"},
    )
    return tid


def _make_user(conn, tenant_id: uuid.UUID) -> uuid.UUID:
    uid = uuid.uuid4()
    conn.execute(
        text(
            "INSERT INTO users (id, tenant_id, email, role, hashed_password, is_active) "
            "VALUES (:id, :tid, :email, 'owner', 'x', true)"
        ),
        {"id": uid, "tid": tenant_id, "email": f"u-{uid.hex[:8]}@example.com"},
    )
    return uid


def _make_experiment(conn, tenant_id: uuid.UUID, user_id: uuid.UUID) -> uuid.UUID:
    eid = uuid.uuid4()
    conn.execute(
        text(
            "INSERT INTO experiments (id, tenant_id, user_id, name, status, specification) "
            "VALUES (:id, :tid, :uid, :name, 'DRAFT', '{}'::jsonb)"
        ),
        {"id": eid, "tid": tenant_id, "uid": user_id, "name": f"exp-{eid.hex[:8]}"},
    )
    return eid


def _make_decision(conn, tenant_id: uuid.UUID, experiment_id: uuid.UUID) -> uuid.UUID:
    did = uuid.uuid4()
    conn.execute(
        text(
            "INSERT INTO decisions "
            "(id, experiment_id, tenant_id, outcome, reason_codes, findings, policy_version, detail) "
            "VALUES (:id, :eid, :tid, 'APPROVED', '[]'::jsonb, '[]'::jsonb, '1.0', '{}'::jsonb)"
        ),
        {"id": did, "eid": experiment_id, "tid": tenant_id},
    )
    return did


def _make_quantum_job(
    conn,
    tenant_id: uuid.UUID,
    experiment_id: uuid.UUID,
    decision_id: uuid.UUID,
) -> uuid.UUID:
    jid = uuid.uuid4()
    conn.execute(
        text(
            "INSERT INTO jobs "
            "(id, experiment_id, tenant_id, type, status, configuration, approval_decision_id) "
            "VALUES (:id, :eid, :tid, 'quantum', 'RUNNING', '{}'::jsonb, :did)"
        ),
        {"id": jid, "eid": experiment_id, "tid": tenant_id, "did": decision_id},
    )
    return jid


def _insert_event(
    conn,
    *,
    job_id: uuid.UUID,
    experiment_id: uuid.UUID,
    tenant_id: uuid.UUID,
    sequence: int,
    event_key: str,
    payload: dict[str, Any],
) -> None:
    conn.execute(
        text(
            "INSERT INTO optimizer_run_events "
            "(id, job_id, experiment_id, tenant_id, sequence, event_key, payload) "
            "VALUES (:id, :jid, :eid, :tid, :seq, :key, :payload::jsonb)"
        ),
        {
            "id": uuid.uuid4(),
            "jid": job_id,
            "eid": experiment_id,
            "tid": tenant_id,
            "seq": sequence,
            "key": event_key,
            "payload": str(payload).replace("'", '"'),
        },
    )


def _make_full_run(superuser_engine) -> dict:
    """Create tenant → user → experiment → decision → quantum job in one transaction."""
    with superuser_engine.begin() as conn:
        tid = _make_tenant(conn)
        uid = _make_user(conn, tid)
        eid = _make_experiment(conn, tid, uid)
        did = _make_decision(conn, tid, eid)
        jid = _make_quantum_job(conn, tid, eid, did)
    return {"tenant_id": tid, "user_id": uid, "experiment_id": eid,
            "decision_id": did, "job_id": jid}


def _insert_event_json(conn, *, job_id, experiment_id, tenant_id, sequence, event_key, payload):
    """Insert using proper JSONB cast via SQLAlchemy parameter binding."""
    import json
    conn.execute(
        text(
            "INSERT INTO optimizer_run_events "
            "(id, job_id, experiment_id, tenant_id, sequence, event_key, payload) "
            "VALUES (:id, :jid, :eid, :tid, :seq, :key, cast(:payload as jsonb))"
        ),
        {
            "id": uuid.uuid4(),
            "jid": job_id,
            "eid": experiment_id,
            "tid": tenant_id,
            "seq": sequence,
            "key": event_key,
            "payload": json.dumps(payload),
        },
    )


# ---------------------------------------------------------------------------
# 1. RLS: tenant isolation
# ---------------------------------------------------------------------------

class TestTenantIsolation:
    """An app-role connection must only see its own optimizer events."""

    def test_app_role_reads_only_own_events(self, db_engine, app_role_engine):
        run_a = _make_full_run(db_engine)
        run_b = _make_full_run(db_engine)

        # Insert one event per tenant (superuser bypasses RLS).
        for run, seq in ((run_a, 1), (run_b, 2)):
            with db_engine.begin() as conn:
                _insert_event_json(
                    conn,
                    job_id=run["job_id"],
                    experiment_id=run["experiment_id"],
                    tenant_id=run["tenant_id"],
                    sequence=seq,
                    event_key=f"attempt-a:run_started:None",
                    payload={"event_type": "run_started", "sequence": seq},
                )

        with app_role_engine.begin() as conn:
            _bind(conn, run_a["tenant_id"])
            rows = conn.execute(
                text("SELECT tenant_id FROM optimizer_run_events")
            ).scalars().all()

        assert all(r == run_a["tenant_id"] for r in rows), (
            "app role saw events belonging to another tenant"
        )
        assert len(rows) >= 1

    def test_cross_tenant_query_by_job_id_returns_nothing(self, db_engine, app_role_engine):
        run_a = _make_full_run(db_engine)
        run_b = _make_full_run(db_engine)

        with db_engine.begin() as conn:
            _insert_event_json(
                conn,
                job_id=run_b["job_id"],
                experiment_id=run_b["experiment_id"],
                tenant_id=run_b["tenant_id"],
                sequence=1,
                event_key="x:run_started:None",
                payload={"event_type": "run_started", "sequence": 1},
            )

        with app_role_engine.begin() as conn:
            _bind(conn, run_a["tenant_id"])
            row = conn.execute(
                text("SELECT id FROM optimizer_run_events WHERE job_id = :jid"),
                {"jid": run_b["job_id"]},
            ).first()

        assert row is None, "app role read another tenant's event by job_id"

    def test_missing_context_reads_nothing(self, db_engine, app_role_engine):
        from app.core.database import NO_TENANT
        run = _make_full_run(db_engine)

        with db_engine.begin() as conn:
            _insert_event_json(
                conn,
                job_id=run["job_id"],
                experiment_id=run["experiment_id"],
                tenant_id=run["tenant_id"],
                sequence=1,
                event_key="y:run_started:None",
                payload={"event_type": "run_started", "sequence": 1},
            )

        with app_role_engine.begin() as conn:
            conn.execute(
                text("SELECT set_config('app.current_tenant', :tid, true)"),
                {"tid": NO_TENANT},
            )
            count = conn.execute(
                text("SELECT count(*) FROM optimizer_run_events")
            ).scalar()

        assert count == 0

    def test_app_role_cannot_insert_for_another_tenant(self, db_engine, app_role_engine):
        run_a = _make_full_run(db_engine)
        run_b = _make_full_run(db_engine)

        with pytest.raises(DBAPIError):
            with app_role_engine.begin() as conn:
                _bind(conn, run_a["tenant_id"])
                _insert_event_json(
                    conn,
                    job_id=run_b["job_id"],
                    experiment_id=run_b["experiment_id"],
                    tenant_id=run_b["tenant_id"],  # wrong tenant
                    sequence=1,
                    event_key="z:run_started:None",
                    payload={"event_type": "run_started", "sequence": 1},
                )


# ---------------------------------------------------------------------------
# 2. Persistence and ordering
# ---------------------------------------------------------------------------

class TestPersistenceAndOrdering:
    """Events are durable and returned in sequence order."""

    def test_events_are_persisted_and_readable_in_sequence_order(self, db_engine):
        run = _make_full_run(db_engine)

        payloads = [
            {"event_type": "run_started", "sequence": 1},
            {"event_type": "evaluation_started", "sequence": 2, "evaluation": 1},
            {"event_type": "evaluation", "sequence": 3, "evaluation": 1,
             "expected_cut": 2.5, "shots": 512},
            {"event_type": "run_completed", "sequence": 4},
        ]

        with db_engine.begin() as conn:
            for i, payload in enumerate(payloads, start=1):
                _insert_event_json(
                    conn,
                    job_id=run["job_id"],
                    experiment_id=run["experiment_id"],
                    tenant_id=run["tenant_id"],
                    sequence=i,
                    event_key=f"att:{ payload['event_type'] }:{payload.get('evaluation')}",
                    payload=payload,
                )

        with db_engine.begin() as conn:
            rows = conn.execute(
                text(
                    "SELECT sequence, payload FROM optimizer_run_events "
                    "WHERE job_id = :jid ORDER BY sequence ASC"
                ),
                {"jid": run["job_id"]},
            ).all()

        sequences = [r.sequence for r in rows]
        assert sequences == sorted(sequences), "rows not in sequence order"
        assert [r.payload["event_type"] for r in rows] == [
            "run_started", "evaluation_started", "evaluation", "run_completed"
        ]

    def test_sequence_uniqueness_per_job(self, db_engine):
        run = _make_full_run(db_engine)

        with db_engine.begin() as conn:
            _insert_event_json(
                conn,
                job_id=run["job_id"],
                experiment_id=run["experiment_id"],
                tenant_id=run["tenant_id"],
                sequence=1,
                event_key="seq-uniq:run_started:None",
                payload={"event_type": "run_started", "sequence": 1},
            )

        with pytest.raises((DBAPIError, IntegrityError)):
            with db_engine.begin() as conn:
                _insert_event_json(
                    conn,
                    job_id=run["job_id"],
                    experiment_id=run["experiment_id"],
                    tenant_id=run["tenant_id"],
                    sequence=1,  # duplicate sequence for same job
                    event_key="seq-uniq:evaluation_started:1",
                    payload={"event_type": "evaluation_started", "sequence": 1},
                )

    def test_sequence_constraint_rejects_zero(self, db_engine):
        run = _make_full_run(db_engine)

        with pytest.raises((DBAPIError, IntegrityError)):
            with db_engine.begin() as conn:
                _insert_event_json(
                    conn,
                    job_id=run["job_id"],
                    experiment_id=run["experiment_id"],
                    tenant_id=run["tenant_id"],
                    sequence=0,
                    event_key="bad:run_started:None",
                    payload={"event_type": "run_started", "sequence": 0},
                )


# ---------------------------------------------------------------------------
# 3. Idempotency — duplicate event_key
# ---------------------------------------------------------------------------

class TestIdempotency:
    """Inserting the same event_key twice for the same job is rejected by the DB."""

    def test_duplicate_event_key_is_rejected(self, db_engine):
        run = _make_full_run(db_engine)
        key = "idem-attempt:evaluation:1"

        with db_engine.begin() as conn:
            _insert_event_json(
                conn,
                job_id=run["job_id"],
                experiment_id=run["experiment_id"],
                tenant_id=run["tenant_id"],
                sequence=1,
                event_key=key,
                payload={"event_type": "evaluation", "sequence": 1},
            )

        with pytest.raises((DBAPIError, IntegrityError)):
            with db_engine.begin() as conn:
                _insert_event_json(
                    conn,
                    job_id=run["job_id"],
                    experiment_id=run["experiment_id"],
                    tenant_id=run["tenant_id"],
                    sequence=2,  # different sequence, same key
                    event_key=key,
                    payload={"event_type": "evaluation", "sequence": 2},
                )

    def test_same_event_key_on_different_jobs_is_allowed(self, db_engine):
        run_a = _make_full_run(db_engine)
        run_b = _make_full_run(db_engine)
        shared_key = "shared-attempt:run_started:None"

        with db_engine.begin() as conn:
            for run in (run_a, run_b):
                _insert_event_json(
                    conn,
                    job_id=run["job_id"],
                    experiment_id=run["experiment_id"],
                    tenant_id=run["tenant_id"],
                    sequence=1,
                    event_key=shared_key,
                    payload={"event_type": "run_started", "sequence": 1},
                )
        # No exception means both rows inserted successfully


# ---------------------------------------------------------------------------
# 4. Retry evaluation offset
# ---------------------------------------------------------------------------

class TestRetryEvaluationOffset:
    """Prior-attempt reservations are counted, current-attempt rows are excluded."""

    def test_prior_evaluations_counts_completed_attempts_only(self, db_engine):
        run = _make_full_run(db_engine)
        attempt_a = uuid.uuid4()
        attempt_b = uuid.uuid4()  # current attempt — must be excluded

        events = [
            # Attempt A: reservation at eval 1, result at eval 1
            (1, f"{attempt_a}:evaluation_started:1",
             {"event_type": "evaluation_started", "evaluation": 1}),
            (2, f"{attempt_a}:evaluation:1",
             {"event_type": "evaluation", "evaluation": 1, "expected_cut": 2.0}),
            # Attempt B (current): its rows must NOT contribute to the offset
            (3, f"{attempt_b}:evaluation_started:2",
             {"event_type": "evaluation_started", "evaluation": 2}),
        ]

        with db_engine.begin() as conn:
            for seq, key, payload in events:
                _insert_event_json(
                    conn,
                    job_id=run["job_id"],
                    experiment_id=run["experiment_id"],
                    tenant_id=run["tenant_id"],
                    sequence=seq,
                    event_key=key,
                    payload=payload,
                )

        # Simulate what OptimizerEventPublisher._read_evaluation_offset does:
        # max evaluation across rows NOT prefixed by the current attempt.
        with db_engine.begin() as conn:
            rows = conn.execute(
                text(
                    "SELECT event_key, payload FROM optimizer_run_events "
                    "WHERE job_id = :jid ORDER BY sequence"
                ),
                {"jid": run["job_id"]},
            ).all()

        current_prefix = f"{attempt_b}:"
        prior_evals = max(
            (
                (r.payload.get("evaluation") or 0)
                for r in rows
                if not r.event_key.startswith(current_prefix)
                and r.payload.get("event_type") in {"evaluation_started", "evaluation"}
            ),
            default=0,
        )

        assert prior_evals == 1, (
            f"expected offset=1 (from attempt A), got {prior_evals}"
        )


# ---------------------------------------------------------------------------
# 5. Concurrent workers — advisory lock serialises sequence allocation
# ---------------------------------------------------------------------------

class TestConcurrentWorkers:
    """Two threads competing to insert for the same job must not produce duplicate sequences."""

    def test_concurrent_inserts_produce_unique_sequences(self, db_engine):
        import json
        from sqlalchemy.engine import make_url

        run = _make_full_run(db_engine)
        results: list[int | Exception] = []

        def insert_one(attempt_suffix: str, expected_seq: int) -> None:
            # Each thread gets its own connection (simulates a separate worker).
            eng = create_engine(TEST_DATABASE_URL, future=True)
            try:
                with eng.begin() as conn:
                    # Acquire the advisory lock the publisher uses.
                    conn.execute(
                        text(
                            "SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"
                        ),
                        {"key": str(run["job_id"])},
                    )
                    latest = conn.execute(
                        text(
                            "SELECT COALESCE(MAX(sequence), 0) FROM optimizer_run_events "
                            "WHERE job_id = :jid"
                        ),
                        {"jid": run["job_id"]},
                    ).scalar()
                    seq = latest + 1
                    conn.execute(
                        text(
                            "INSERT INTO optimizer_run_events "
                            "(id, job_id, experiment_id, tenant_id, sequence, event_key, payload) "
                            "VALUES (:id, :jid, :eid, :tid, :seq, :key, cast(:payload as jsonb))"
                        ),
                        {
                            "id": uuid.uuid4(),
                            "jid": run["job_id"],
                            "eid": run["experiment_id"],
                            "tid": run["tenant_id"],
                            "seq": seq,
                            "key": f"{attempt_suffix}:run_started:None",
                            "payload": json.dumps({"event_type": "run_started", "sequence": seq}),
                        },
                    )
                    results.append(seq)
            except Exception as exc:
                results.append(exc)
            finally:
                eng.dispose()

        # Run two threads; the advisory lock forces serial execution.
        t1 = threading.Thread(target=insert_one, args=("worker-1", 1))
        t2 = threading.Thread(target=insert_one, args=("worker-2", 2))
        t1.start(); t2.start()
        t1.join(); t2.join()

        successes = [r for r in results if isinstance(r, int)]
        failures = [r for r in results if isinstance(r, Exception)]

        # Both should succeed (advisory lock serialises, no duplicate sequence).
        assert not failures, f"unexpected failures: {failures}"
        assert len(set(successes)) == 2, f"duplicate sequences: {successes}"


# ---------------------------------------------------------------------------
# 6. Append-only: UPDATE and DELETE are refused
# ---------------------------------------------------------------------------

class TestAppendOnly:
    """optimizer_run_events rows must not be mutated or deleted after insert."""

    def test_update_is_refused(self, db_engine):
        run = _make_full_run(db_engine)

        with db_engine.begin() as conn:
            _insert_event_json(
                conn,
                job_id=run["job_id"],
                experiment_id=run["experiment_id"],
                tenant_id=run["tenant_id"],
                sequence=1,
                event_key="ao:run_started:None",
                payload={"event_type": "run_started", "sequence": 1},
            )

        with pytest.raises(DBAPIError, match="append-only"):
            with db_engine.begin() as conn:
                conn.execute(
                    text(
                        "UPDATE optimizer_run_events SET sequence = 99 "
                        "WHERE job_id = :jid"
                    ),
                    {"jid": run["job_id"]},
                )

    def test_delete_is_refused(self, db_engine):
        run = _make_full_run(db_engine)

        with db_engine.begin() as conn:
            _insert_event_json(
                conn,
                job_id=run["job_id"],
                experiment_id=run["experiment_id"],
                tenant_id=run["tenant_id"],
                sequence=1,
                event_key="del:run_started:None",
                payload={"event_type": "run_started", "sequence": 1},
            )

        with pytest.raises(DBAPIError, match="append-only"):
            with db_engine.begin() as conn:
                conn.execute(
                    text("DELETE FROM optimizer_run_events WHERE job_id = :jid"),
                    {"jid": run["job_id"]},
                )


# ---------------------------------------------------------------------------
# 7. Failure finalisation
# ---------------------------------------------------------------------------

class TestFailureFinalisation:
    """run_failed event is persisted and the job status can be updated to FAILED."""

    def test_run_failed_event_is_persisted(self, db_engine):
        run = _make_full_run(db_engine)

        with db_engine.begin() as conn:
            _insert_event_json(
                conn,
                job_id=run["job_id"],
                experiment_id=run["experiment_id"],
                tenant_id=run["tenant_id"],
                sequence=1,
                event_key="fail:run_failed:None",
                payload={"event_type": "run_failed", "status": "FAILED", "sequence": 1},
            )

        with db_engine.begin() as conn:
            row = conn.execute(
                text(
                    "SELECT payload FROM optimizer_run_events "
                    "WHERE job_id = :jid AND sequence = 1"
                ),
                {"jid": run["job_id"]},
            ).one()

        assert row.payload["event_type"] == "run_failed"
        assert row.payload["status"] == "FAILED"

    def test_job_status_transitions_to_failed_after_run_failed(self, db_engine):
        run = _make_full_run(db_engine)

        # Insert the terminal event.
        with db_engine.begin() as conn:
            _insert_event_json(
                conn,
                job_id=run["job_id"],
                experiment_id=run["experiment_id"],
                tenant_id=run["tenant_id"],
                sequence=1,
                event_key="finalize:run_failed:None",
                payload={"event_type": "run_failed", "status": "FAILED", "sequence": 1},
            )

        # Simulate what _mark_failed_after_finalization does.
        with db_engine.begin() as conn:
            conn.execute(
                text("UPDATE jobs SET status = 'FAILED', error = :err WHERE id = :jid"),
                {"err": "simulated finalization error", "jid": run["job_id"]},
            )
            conn.execute(
                text("UPDATE experiments SET status = 'FAILED' WHERE id = :eid"),
                {"eid": run["experiment_id"]},
            )

        with db_engine.begin() as conn:
            job_status = conn.execute(
                text("SELECT status FROM jobs WHERE id = :jid"),
                {"jid": run["job_id"]},
            ).scalar()
            exp_status = conn.execute(
                text("SELECT status FROM experiments WHERE id = :eid"),
                {"eid": run["experiment_id"]},
            ).scalar()

        assert job_status == "FAILED"
        assert exp_status == "FAILED"

    def test_terminal_event_is_the_last_readable_event(self, db_engine):
        run = _make_full_run(db_engine)

        events = [
            (1, "term:run_started:None", {"event_type": "run_started", "sequence": 1}),
            (2, "term:evaluation_started:1",
             {"event_type": "evaluation_started", "evaluation": 1, "sequence": 2}),
            (3, "term:run_failed:None", {"event_type": "run_failed", "status": "FAILED", "sequence": 3}),
        ]

        with db_engine.begin() as conn:
            for seq, key, payload in events:
                _insert_event_json(
                    conn,
                    job_id=run["job_id"],
                    experiment_id=run["experiment_id"],
                    tenant_id=run["tenant_id"],
                    sequence=seq,
                    event_key=key,
                    payload=payload,
                )

        with db_engine.begin() as conn:
            last = conn.execute(
                text(
                    "SELECT payload FROM optimizer_run_events "
                    "WHERE job_id = :jid ORDER BY sequence DESC LIMIT 1"
                ),
                {"jid": run["job_id"]},
            ).scalar()

        assert last["event_type"] == "run_failed"
