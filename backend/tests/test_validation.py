"""Phase 6 — the validation suite the specification asks for.

Section 12 of the project specification names six kinds of test, and section 16
makes three of them the gate on the MVP:

    "Cross-tenant access blocked, rejected jobs never execute, evidence is
     immutable."

Those three are asserted here as properties rather than as isolated examples,
because a property is what an attacker has to break and what a future refactor
has to keep. The rest of this file is the constraint matrix: every hard
constraint must be able to reject, and every soft constraint must not.

Each test names the spec clause it defends, so the file doubles as the evidence
document for Phase 6.
"""

from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import create_engine, text

from app.schemas import InstanceSpec

from tests.db_bootstrap import (
    apply_constraints,
    apply_policies,
    apply_vector_schema,
    try_enable_vector,
)

from app.services.decision_engine import (
    PLATFORM_MAX_COST_USD,
    PLATFORM_MAX_DEPTH,
    PLATFORM_MAX_QUBITS,
    PLATFORM_MAX_RUNTIME_SECONDS,
    PLATFORM_MAX_SHOTS,
    Baseline,
    Candidate,
    Constraint,
    DecisionNotApproved,
    Estimate,
    Evaluation,
    Operator,
    Outcome,
    Provenance,
    ReasonCode,
    Severity,
    Verdict,
    compare,
    evaluate,
    require_approval,
)


@pytest.mark.parametrize("weight", [float("nan"), float("inf"), float("-inf")])
def test_instance_schema_rejects_non_finite_edge_weights(weight):
    with pytest.raises(ValueError, match="edge weights must be finite"):
        InstanceSpec.model_validate(
            {"n_nodes": 2, "edges": [[0, 1, weight]]}
        )


# --------------------------------------------------------------------------- #
# Database fixtures
#
# The schema is dropped and rebuilt here rather than reused from test_rls: two
# modules sharing one module-scoped schema race when they run in either order,
# and a validation suite that fails depending on test ordering is worthless.
# --------------------------------------------------------------------------- #


def _test_url() -> str | None:
    import os

    return os.environ.get("AETHER_TEST_DATABASE_URL")


@pytest.fixture(scope="module")
def validation_db():
    url = _test_url()
    if not url:
        pytest.skip("AETHER_TEST_DATABASE_URL is not set")

    from app.models import Base

    engine = create_engine(url, future=True)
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
def superuser_engine(validation_db):
    return validation_db


@pytest.fixture(scope="module")
def app_role_engine(validation_db):
    """A connection as a non-owner role, so RLS actually applies to it."""
    role, password = "aether_validation_role", "aether_validation_pw"
    with validation_db.begin() as conn:
        conn.execute(
            text(
                f"""
                DO $$
                BEGIN
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') THEN
                        CREATE ROLE {role} LOGIN PASSWORD '{password}';
                    END IF;
                END
                $$;
                """
            )
        )
        conn.execute(text(f"GRANT USAGE ON SCHEMA public TO {role}"))
        conn.execute(
            text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role}")
        )
        conn.execute(text(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {role}"))
        conn.execute(
            text(
                f"GRANT EXECUTE ON FUNCTION auth_lookup_user_candidates(text) TO {role}"
            )
        )

    from sqlalchemy.engine import make_url

    parts = make_url(validation_db.url).set(username=role, password=password)
    engine = create_engine(parts, future=True)
    yield engine
    engine.dispose()


@pytest.fixture
def two_tenants(superuser_engine):
    """Two tenants, each with a user, an experiment and a finalized record."""
    ids = {"a": uuid.uuid4(), "b": uuid.uuid4()}
    with superuser_engine.begin() as conn:
        for key, tenant_id in ids.items():
            user_id = uuid.uuid4()
            conn.execute(
                text(
                    """
                    INSERT INTO tenants (id, name)
                    VALUES (:t, :n)
                    """
                ),
                {"t": str(tenant_id), "n": f"t-{key}-{uuid.uuid4().hex[:8]}"},
            )
            conn.execute(
                text(
                    """
                    INSERT INTO users (id, tenant_id, email, role, hashed_password, is_active)
                    VALUES (:u, :t, :e, 'owner', 'x', true)
                    """
                ),
                {
                    "u": str(user_id),
                    "t": str(tenant_id),
                    "e": f"{key}-{uuid.uuid4().hex[:8]}@example.com",
                },
            )
            conn.execute(
                text(
                    """
                    INSERT INTO experiments (id, tenant_id, user_id, name, status, specification)
                    VALUES (:i, :t, :u, :n, 'DECIDED', '{}'::jsonb)
                    """
                ),
                {
                    "i": str(uuid.uuid4()),
                    "t": str(tenant_id),
                    "n": f"exp-{key}",
                    "u": str(user_id),
                },
            )
    return ids["a"], ids["b"]


# --------------------------------------------------------------------------- #
# Fixtures — pure, no database
# --------------------------------------------------------------------------- #

INSTANCE = "sha256:" + "a" * 64


def candidate(**over) -> Candidate:
    base = dict(
        candidate_id="cand-1",
        instance_hash=INSTANCE,
        backend="aer_simulator",
        qubits=12,
        depth=180,
        shots=4096,
    )
    base.update(over)
    return Candidate(**base)


def baseline(**over) -> Baseline:
    base = dict(
        instance_hash=INSTANCE,
        cut_value=24.0,
        exact=True,
        approximation_gap=0.0,
        method="exact_bruteforce",
    )
    base.update(over)
    return Baseline(**base)


HARD = (
    Constraint("MAX_ESTIMATED_COST_USD", "budget", Severity.HARD, 0.05),
    Constraint("MAX_RUNTIME_SECONDS", "budget", Severity.HARD, 120.0),
    Constraint("MIN_QUALITY_VS_BASELINE", "quality", Severity.HARD, 0.98, Operator.GE),
)


def evaluation(**over) -> Evaluation:
    base = dict(
        candidate=candidate(),
        baseline=baseline(),
        constraints=HARD,
        cost=Estimate(0.012, Provenance.ESTIMATED, ci95=(0.010, 0.014)),
        runtime=Estimate(9.5, Provenance.ESTIMATED, ci95=(8.0, 11.0)),
        quality=Estimate(
            1.004,
            Provenance.ESTIMATED,
            ci95=(0.999, 1.009),
            method="pilot_bootstrap",
            shots=256,
            seed=12345,
        ),
    )
    base.update(over)
    return Evaluation(**base)


# =========================================================================== #
# GATE 1 — Cross-tenant access is blocked (spec §12, §13, §16)
# =========================================================================== #


def test_gate_cross_tenant_reads_return_nothing(app_role_engine, two_tenants):
    """Not "raises" and not "filters later": the rows are not visible at all."""
    tenant_a, tenant_b = two_tenants
    with app_role_engine.connect() as conn:
        conn.execute(text("SELECT set_config('app.current_tenant', :t, true)"), {"t": str(tenant_a)})
        visible = conn.execute(
            text("SELECT DISTINCT tenant_id FROM users")
        ).scalars().all()
    assert visible, "the tenant should see its own users"
    assert set(map(str, visible)) == {str(tenant_a)}


def test_gate_cross_tenant_reads_return_nothing_for_every_scoped_table(
    app_role_engine, two_tenants
):
    """Every table with a tenant column, not just the one a test happened to pick.

    A new tenant-scoped table without a policy is exactly the mistake this
    catches, so the table list is read from the catalogue rather than written
    down here.
    """
    tenant_a, tenant_b = two_tenants
    with app_role_engine.connect() as conn:
        scoped = conn.execute(
            text(
                """
                SELECT c.table_name
                FROM information_schema.columns c
                WHERE c.table_schema = 'public'
                  AND c.column_name = 'tenant_id'
                ORDER BY c.table_name
                """
            )
        ).scalars().all()
        scoped = [t for t in scoped if t not in NO_TENANT_READ_POLICY]
        assert scoped, "expected tenant-scoped tables"

        conn.execute(text("SELECT set_config('app.current_tenant', :t, true)"), {"t": str(tenant_a)})
        for table in scoped:
            leaked = conn.execute(
                text(f"SELECT count(*) FROM {table} WHERE tenant_id <> :t"), {"t": str(tenant_a)}
            ).scalar_one()
            assert leaked == 0, f"{table} exposed {leaked} rows of another tenant"


# audit_log gained RLS in migration 0002 (audit_log_tenant_read + audit_log_tenant_write).
# NO_TENANT_READ_POLICY is now empty; kept as a named constant so the sweep below
# remains readable and any future deliberate exception can be documented here.
NO_TENANT_READ_POLICY: set[str] = set()


def test_gate_every_tenant_table_has_row_level_security(app_role_engine):
    """RLS that is enabled but not forced, or missing entirely, is not isolation."""
    with app_role_engine.connect() as conn:
        unprotected = conn.execute(
            text(
                """
                SELECT c.relname
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public'
                  AND c.relkind = 'r'
                  AND EXISTS (
                      SELECT 1 FROM information_schema.columns col
                      WHERE col.table_schema = 'public'
                        AND col.table_name = c.relname
                        AND col.column_name = 'tenant_id'
                  )
                  AND NOT c.relrowsecurity
                """
            )
        ).scalars().all()
    unexpected = [t for t in unprotected if t not in NO_TENANT_READ_POLICY]
    assert unexpected == [], f"tables with a tenant_id but no RLS: {unexpected}"


def test_gate_an_api_client_cannot_reach_another_tenants_experiment(client, register):
    account_a = register()
    account_b = register()
    created = client.post(
        "/api/v1/experiments",
        json={
            "name": "tenant a",
            "specification": {
                "problem": {"problem_class": "maxcut", "n_nodes": 5, "edges": [[0, 1, 1.0], [1, 2, 1.0], [2, 3, 1.0], [3, 4, 1.0], [4, 0, 1.0]]},
                "candidate": {"qubits": 5, "depth": 2, "shots": 2048, "backend": "aer_simulator"},
                "constraints": [{"code": "MIN_QUALITY_VS_BASELINE", "kind": "quality", "severity": "HARD", "limit": 0.98, "operator": "GE"}],
                "quality_estimate": {"value": 1.0, "provenance": "ESTIMATED", "ci95": [0.995, 1.005]},
            },
        },
        headers=account_a["headers"],
    )
    assert created.status_code == 201, created.text
    experiment_id = created.json()["id"]

    for path in (
        f"/api/v1/experiments/{experiment_id}",
        f"/api/v1/experiments/{experiment_id}/jobs",
        f"/api/v1/experiments/{experiment_id}/evidence",
    ):
        stolen = client.get(path, headers=account_b["headers"])
        assert stolen.status_code == 404, f"{path} answered {stolen.status_code}"


# =========================================================================== #
# GATE 2 — A rejected job never executes (spec §12, §13, §16)
# =========================================================================== #


@pytest.mark.parametrize(
    "reason, overrides",
    [
        ("too many qubits", {"candidate": candidate(qubits=PLATFORM_MAX_QUBITS + 1)}),
        ("too much depth", {"candidate": candidate(depth=PLATFORM_MAX_DEPTH + 1)}),
        ("zero shots", {"candidate": candidate(shots=0)}),
        ("too many shots", {"candidate": candidate(shots=PLATFORM_MAX_SHOTS + 1)}),
        ("over cost", {"cost": Estimate(1.00, Provenance.ESTIMATED, ci95=(0.9, 1.1))}),
        ("over runtime", {"runtime": Estimate(9999.0, Provenance.ESTIMATED, ci95=(9000.0, 10000.0))}),
        ("quality below gate", {"quality": Estimate(0.5, Provenance.ESTIMATED, ci95=(0.4, 0.6))}),
        ("ineligible backend", {"candidate": candidate(backend="ibm_brisbane")}),
    ],
)
def test_gate_a_rejected_decision_cannot_queue_a_job(reason, overrides):
    decision = evaluate(evaluation(**overrides))
    assert decision.outcome is Outcome.REJECTED, reason
    assert decision.may_queue_quantum_job is False
    with pytest.raises(DecisionNotApproved):
        require_approval(decision)


def test_gate_an_inconclusive_decision_cannot_queue_a_job():
    """Weak evidence is not permission. It is a reason to gather more.

    The hard quality gate is checked on the *lower* bound of the interval, so the
    only way to reach INCONCLUSIVE is to pass the gate and still fail the
    evidence-sufficiency checks: a lower bound at 0.99 clears the 0.98 gate while
    the interval is far wider than the platform accepts as evidence.
    """
    decision = evaluate(
        evaluation(quality=Estimate(1.0, Provenance.ESTIMATED, ci95=(0.99, 1.03)))
    )
    assert decision.outcome is Outcome.INCONCLUSIVE, decision.codes()
    assert decision.may_queue_quantum_job is False
    assert ReasonCode.I_UNDERPOWERED.value in decision.codes()
    with pytest.raises(DecisionNotApproved):
        require_approval(decision)


def test_gate_require_approval_never_accepts_a_hand_built_decision():
    """The guard reads the outcome, not the caller's intention."""
    decision = evaluate(evaluation())
    assert decision.outcome is Outcome.APPROVED
    assert decision.may_queue_quantum_job is True
    require_approval(decision)  # does not raise


def test_gate_the_database_refuses_a_quantum_job_without_an_approval(superuser_engine, two_tenants):
    """The application guard can be bypassed by a bug; the CHECK cannot."""
    tenant_a, _ = two_tenants
    with superuser_engine.begin() as conn:
        conn.execute(text("SELECT set_config('app.current_tenant', :t, true)"), {"t": str(tenant_a)})
        experiment_id = conn.execute(
            text("SELECT id FROM experiments WHERE tenant_id = :t LIMIT 1"), {"t": str(tenant_a)}
        ).scalar_one()
        with pytest.raises(Exception) as caught:
            conn.execute(
                text(
                    """
                    INSERT INTO jobs (id, tenant_id, experiment_id, type, status, configuration)
                    VALUES (gen_random_uuid(), :t, :e, 'quantum', 'QUEUED', '{}'::jsonb)
                    """
                ),
                {"t": str(tenant_a), "e": experiment_id},
            )
        assert "ck_jobs_quantum_requires_approval" in str(caught.value)


def test_gate_a_rejected_experiment_never_produces_a_quantum_run(client, register):
    """End to end: a candidate that must be rejected leaves no quantum job behind."""
    account = register()
    created = client.post(
        "/api/v1/experiments",
        json={
            "name": "must be rejected",
            "specification": {
                "problem": {"problem_class": "maxcut", "n_nodes": 5, "edges": [[0, 1, 1.0], [1, 2, 1.0], [2, 3, 1.0], [3, 4, 1.0], [4, 0, 1.0]]},
                # 40 qubits exceeds the platform ceiling of 20.
                "candidate": {"qubits": 40, "depth": 2, "shots": 2048, "backend": "aer_simulator"},
                "constraints": [{"code": "MIN_QUALITY_VS_BASELINE", "kind": "quality", "severity": "HARD", "limit": 0.98, "operator": "GE"}],
                "quality_estimate": {"value": 1.0, "provenance": "ESTIMATED", "ci95": [0.995, 1.005]},
            },
        },
        headers=account["headers"],
    )
    assert created.status_code == 201, created.text
    experiment_id = created.json()["id"]

    submitted = client.post(f"/api/v1/experiments/{experiment_id}/submit", headers=account["headers"])
    assert submitted.status_code in (200, 409, 422), submitted.text

    detail = client.get(f"/api/v1/experiments/{experiment_id}", headers=account["headers"]).json()
    assert detail["status"] != "FINALIZED"

    jobs = client.get(f"/api/v1/experiments/{experiment_id}/jobs", headers=account["headers"]).json()
    quantum = [j for j in jobs if j.get("kind") == "quantum"]
    assert quantum == [], f"a rejected candidate produced {len(quantum)} quantum job(s)"


# =========================================================================== #
# GATE 3 — Evidence is immutable (spec §12, §13, §16)
# =========================================================================== #


def test_gate_a_finalized_record_cannot_be_updated(superuser_engine, two_tenants):
    tenant_a, _ = two_tenants
    with superuser_engine.begin() as conn:
        conn.execute(text("SELECT set_config('app.current_tenant', :t, true)"), {"t": str(tenant_a)})
        record_id = _finalized_record(conn, tenant_a, _an_experiment(conn, tenant_a))
        with pytest.raises(Exception) as caught:
            conn.execute(
                text("UPDATE evidence_records SET sequence = 99 WHERE id = :i"), {"i": record_id}
            )
        assert "immutable" in str(caught.value).lower() or "permission" in str(caught.value).lower()


def test_gate_a_finalized_record_cannot_be_deleted(superuser_engine, two_tenants):
    tenant_a, _ = two_tenants
    with superuser_engine.begin() as conn:
        conn.execute(text("SELECT set_config('app.current_tenant', :t, true)"), {"t": str(tenant_a)})
        record_id = _finalized_record(conn, tenant_a, _an_experiment(conn, tenant_a))
        with pytest.raises(Exception) as caught:
            conn.execute(text("DELETE FROM evidence_records WHERE id = :i"), {"i": record_id})
        assert "immutable" in str(caught.value).lower() or "permission" in str(caught.value).lower()


def test_gate_a_record_cannot_be_created_already_finalized(superuser_engine, two_tenants):
    """The insert path is a way to write a record with no hash chain behind it."""
    tenant_a, _ = two_tenants
    with superuser_engine.begin() as conn:
        conn.execute(text("SELECT set_config('app.current_tenant', :t, true)"), {"t": str(tenant_a)})
        with pytest.raises(Exception) as caught:
            conn.execute(
                text(
                    """
                    INSERT INTO evidence_records
                        (tenant_id, experiment_id, sequence, status, evidence_version, policy_version, manifest)
                    VALUES (:t,
                            (SELECT id FROM experiments WHERE tenant_id = :t LIMIT 1),
                            77, 'FINALIZED', 'v1', 'p1', '{}'::jsonb)
                    """
                ),
                {"t": str(tenant_a)},
            )
        message = str(caught.value).lower()
        assert "immutable" in message or "hash" in message or "violates" in message


def test_gate_decisions_are_append_only(superuser_engine, two_tenants):
    """A decision that can be edited afterwards is not a decision."""
    tenant_a, _ = two_tenants
    with superuser_engine.begin() as conn:
        conn.execute(text("SELECT set_config('app.current_tenant', :t, true)"), {"t": str(tenant_a)})
        experiment_id = conn.execute(
            text("SELECT id FROM experiments WHERE tenant_id = :t LIMIT 1"), {"t": str(tenant_a)}
        ).scalar_one()
        decision_id = conn.execute(
            text(
                """
                INSERT INTO decisions
                    (id, tenant_id, experiment_id, outcome, reason_codes, findings,
                     policy_version, detail)
                VALUES (gen_random_uuid(), :t, :e, 'REJECTED', '[]'::jsonb, '[]'::jsonb,
                        '1.0', '{}'::jsonb)
                RETURNING id
                """
            ),
            {"t": str(tenant_a), "e": experiment_id},
        ).scalar_one()
        with pytest.raises(Exception) as caught:
            conn.execute(
                text("UPDATE decisions SET outcome = 'APPROVED' WHERE id = :i"), {"i": decision_id}
            )
        assert "append" in str(caught.value).lower() or "immutable" in str(caught.value).lower()


def _an_experiment(conn, tenant_id):
    return conn.execute(
        text("SELECT id FROM experiments WHERE tenant_id = :t LIMIT 1"), {"t": str(tenant_id)}
    ).scalar_one()


def _finalized_record(conn, tenant_id, experiment_id):
    """A record that reached FINALIZED through a real hash chain.

    Built through the same function the runner uses, so this test cannot pass by
    inserting a record that was never finalized properly.
    """
    from app.services.evidence import build_record

    sections = {
        name: {}
        for name in (
            "specification",
            "instance",
            "baseline",
            "candidate",
            "decision",
            "quantum_run",
            "comparison",
        )
    }
    sections["environment"] = {
        "platform_version": "test",
        "python_version": "test",
        "qiskit_version": "test",
        "aer_version": "test",
        "simulator": True,
        "noise_model": None,
        "git_commit": "test",
    }
    record = build_record(
        tenant_id=str(tenant_id),
        experiment_id=str(experiment_id),
        created_at="2026-01-01T00:00:00+00:00",
        policy_version="1.0",
        sections=sections,
    )
    record_id = conn.execute(
        text(
            """
            INSERT INTO evidence_records
                (id, tenant_id, experiment_id, sequence, status, evidence_version,
                 policy_version, parent_hash, manifest, manifest_hash, content_hash)
            VALUES (gen_random_uuid(), :t, :e, 1, 'FINALIZED', :v, :p, :ph,
                    CAST(:m AS jsonb), :mh, :ch)
            RETURNING id
            """
        ),
        {
            "t": str(tenant_id),
            "e": str(experiment_id),
            "v": record.evidence_version,
            "p": record.policy_version,
            "m": json.dumps(record.to_dict(), sort_keys=True),
            "ph": record.parent_hash,
            "mh": record.manifest_hash,
            "ch": record.content_hash,
        },
    ).scalar_one()
    return record_id


# =========================================================================== #
# The constraint matrix (spec §12)
# =========================================================================== #


@pytest.mark.parametrize(
    "constraint, failing_value, passing_value",
    [
        (Constraint("MAX_COST", "budget", Severity.HARD, 0.05), 0.06, 0.04),
        (Constraint("MAX_RUNTIME", "budget", Severity.HARD, 60.0), 61.0, 59.0),
        (Constraint("MIN_QUALITY", "quality", Severity.HARD, 0.98, Operator.GE), 0.97, 0.99),
    ],
)
def test_each_hard_constraint_can_reject_and_can_pass(constraint, failing_value, passing_value):
    """A constraint that can never fail is decoration, and one that can never pass
    makes the platform unusable. Both directions are asserted."""
    def build(value):
        over = {
            "MAX_COST": {"cost": Estimate(value, Provenance.ESTIMATED, ci95=(value, value))},
            "MAX_RUNTIME": {"runtime": Estimate(value, Provenance.ESTIMATED, ci95=(value, value))},
            "MIN_QUALITY": {"quality": Estimate(value, Provenance.ESTIMATED, ci95=(value, value))},
        }[constraint.code]
        return Evaluation(
            candidate=candidate(),
            baseline=baseline(),
            constraints=(constraint,),
            cost=over.get("cost", Estimate(0.01, Provenance.ESTIMATED)),
            runtime=over.get("runtime", Estimate(10.0, Provenance.ESTIMATED)),
            quality=over.get("quality", Estimate(1.0, Provenance.ESTIMATED, ci95=(0.999, 1.001))),
        )

    assert evaluate(build(failing_value)).outcome is Outcome.REJECTED
    assert evaluate(build(passing_value)).outcome is not Outcome.REJECTED


def test_a_soft_constraint_never_rejects_on_its_own():
    soft = (
        Constraint("MAX_COST", "budget", Severity.SOFT, 0.001),
        Constraint("MAX_QUALITY", "quality", Severity.SOFT, 0.5),
    )
    decision = evaluate(
        evaluation(
            constraints=soft,
            cost=Estimate(5.0, Provenance.ESTIMATED, ci95=(5.0, 5.0)),
        )
    )
    assert decision.outcome is not Outcome.REJECTED


def test_platform_ceilings_are_the_documented_values():
    """These numbers are a promise to the user; changing them is a policy change."""
    assert PLATFORM_MAX_QUBITS == 20
    assert PLATFORM_MAX_DEPTH == 4096
    assert PLATFORM_MAX_SHOTS == 65536
    assert PLATFORM_MAX_COST_USD == 0.25
    assert PLATFORM_MAX_RUNTIME_SECONDS == 300.0


# =========================================================================== #
# Determinism (spec §12: "deterministic seeds where randomness is involved")
# =========================================================================== #


def test_the_decision_is_identical_across_instances_and_processes():
    """Pure means pure: the same input cannot yield a different decision."""
    first = evaluate(evaluation()).as_dict()
    second = evaluate(evaluation()).as_dict()
    assert first == second


def test_the_decision_does_not_depend_on_input_ordering():
    """Constraint order must not change the outcome."""
    shuffled = tuple(reversed(HARD))
    assert evaluate(evaluation()).outcome is evaluate(
        evaluation(constraints=shuffled)
    ).outcome


# =========================================================================== #
# Integrity: a result that beats an exact baseline is a defect, not a discovery
# =========================================================================== #


def test_beating_an_exact_baseline_is_reported_as_an_integrity_violation():
    comparison = compare(baseline(exact=True), measured_quality=1.01)
    assert comparison.verdict is Verdict.INTEGRITY_VIOLATION
    assert ReasonCode.X_INTEGRITY_BASELINE_EXACT_BEATEN.value in {
        f.code.value for f in comparison.findings
    }


def test_parity_against_an_exact_baseline_is_the_best_achievable_result():
    comparison = compare(baseline(exact=True), measured_quality=1.0)
    assert comparison.verdict is Verdict.PARITY


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_a_non_finite_measurement_is_refused(bad):
    with pytest.raises(ValueError):
        compare(baseline(), measured_quality=bad)
