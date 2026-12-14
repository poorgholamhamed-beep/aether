"""Technical validation: input boundaries, auth hardening and API contracts.

The pure tests run without a database. The integration tests are marked
``requires_db`` and exercise the FastAPI app against PostgreSQL exactly as a
client would. ``xfail(strict=True)`` tests mark confirmed technical defects
(``DEFECT-Txx``) that the current implementation violates.
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

import jwt
import pytest

from app.core.config import settings
from app.core.security import TokenError, decode_token, hash_password, verify_password
from app.services.decision_engine import PLATFORM_MAX_COST_USD
from tests.conftest import requires_db


@pytest.fixture(scope="module", autouse=True)
def _ensure_schema():
    """Rebuild the schema for this module, independent of test execution order.

    Other modules rebuild or drop the schema in their own module-scoped
    fixtures; without this, running this module after one of them would see no
    tables. Setup only; teardown leaves the tables in place for later modules.
    """
    url = os.environ.get("AETHER_TEST_DATABASE_URL")
    if not url:
        yield
        return

    from sqlalchemy import create_engine

    from app.models import Base
    from tests.db_bootstrap import (
        apply_constraints,
        apply_policies,
        apply_vector_schema,
        try_enable_vector,
    )

    engine = create_engine(url, future=True)
    try_enable_vector(engine)
    with engine.begin() as conn:
        Base.metadata.drop_all(conn)
        Base.metadata.create_all(conn)
    apply_vector_schema(engine)
    apply_policies(engine)
    apply_constraints(engine)
    yield
    engine.dispose()

# =========================================================================== #
# Pure security / boundary tests
# =========================================================================== #


def test_expired_access_token_is_refused():
    past = datetime.now(timezone.utc) - timedelta(minutes=5)
    token = jwt.encode(
        {
            "sub": str(uuid.uuid4()),
            "tenant_id": str(uuid.uuid4()),
            "role": "owner",
            "type": "access",
            "iat": int((past - timedelta(minutes=1)).timestamp()),
            "exp": int(past.timestamp()),
        },
        settings.jwt_secret,
        algorithm=settings.jwt_algorithm,
    )
    with pytest.raises(TokenError, match="expired"):
        decode_token(token)


def test_unsigned_alg_none_token_is_refused():
    token = jwt.encode(
        {
            "sub": str(uuid.uuid4()),
            "tenant_id": str(uuid.uuid4()),
            "type": "access",
        },
        key="",
        algorithm="none",
    )
    with pytest.raises(TokenError):
        decode_token(token)


def test_multibyte_password_longer_than_bcrypt_limit_is_refused_not_truncated():
    # 40 characters but 80 UTF-8 bytes: bcrypt would truncate if not guarded.
    oversized = "\u00e9" * 40
    with pytest.raises(ValueError):
        hash_password(oversized)
    valid_hash = hash_password("a valid long password")
    assert verify_password(oversized, valid_hash) is False


# =========================================================================== #
# Integration helpers
# =========================================================================== #

TRIANGLE_PROBLEM = {
    "problem_class": "maxcut",
    "n_nodes": 3,
    "edges": [[0, 1, 1.0], [1, 2, 1.0], [2, 0, 1.0]],
}


def _approvable_spec(**candidate_over) -> dict:
    candidate = {
        "qubits": 3,
        "depth": 2,
        "shots": 128,
        "backend": "aer_simulator",
        "seed": 3,
        "cost_estimate": {"value": 0.0, "provenance": "estimated"},
        "runtime_estimate": {"value": 0.5, "provenance": "estimated"},
        "quality_estimate": {
            "value": 1.0,
            "provenance": "estimated",
            "ci95": [0.995, 1.0],
        },
    }
    candidate.update(candidate_over)
    return {"problem": dict(TRIANGLE_PROBLEM), "candidate": candidate}


def _post_experiment(client, headers, spec, name="test"):
    return client.post(
        "/api/v1/experiments",
        json={"name": name, "specification": spec},
        headers=headers,
    )


# =========================================================================== #
# Integration: authentication and authorization
# =========================================================================== #


@requires_db
@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/experiments",
        "/api/v1/backends",
        "/api/v1/dashboard/summary",
        "/api/v1/settings/policies",
    ],
)
def test_protected_endpoints_require_a_bearer_token(client, path):
    assert client.get(path).status_code == 401


@requires_db
def test_refresh_token_is_not_accepted_as_an_access_token(client, register):
    account = register()
    response = client.get(
        "/api/v1/experiments",
        headers={"Authorization": f"Bearer {account['tokens']['refresh_token']}"},
    )
    assert response.status_code == 401


@requires_db
def test_a_hard_policy_cannot_be_relaxed_through_the_api(client, register):
    account = register()
    created = client.post(
        "/api/v1/settings/policies",
        json={"code": "TENANT_HARD_LIMIT", "value": {"limit": 0.01}, "is_hard": True},
        headers=account["headers"],
    )
    assert created.status_code == 200, created.text

    relaxed = client.post(
        "/api/v1/settings/policies",
        json={"code": "TENANT_HARD_LIMIT", "value": {"limit": 999.0}, "is_hard": False},
        headers=account["headers"],
    )
    assert relaxed.status_code == 403


# =========================================================================== #
# Integration: experiment input validation
# =========================================================================== #


@requires_db
@pytest.mark.parametrize(
    "problem",
    [
        {"problem_class": "maxcut", "n_nodes": 3, "edges": [[0, 0, 1.0]]},  # self-loop
        {"problem_class": "maxcut", "n_nodes": 3, "edges": [[0, 1, 0.0]]},  # zero weight
        {"problem_class": "maxcut", "n_nodes": 3, "edges": [[0, 1, -1.0]]},  # negative weight
        {"problem_class": "maxcut", "n_nodes": 3, "edges": [[0, 3, 1.0]]},  # node out of range
        {"problem_class": "maxcut", "n_nodes": 1, "edges": []},  # too few nodes
    ],
)
def test_malformed_graph_instances_are_rejected_at_creation(client, register, problem):
    account = register()
    spec = {"problem": problem, "candidate": {"qubits": 3, "depth": 2, "shots": 128}}
    response = _post_experiment(client, account["headers"], spec)
    assert response.status_code == 422, response.text


@requires_db
@pytest.mark.xfail(
    strict=True,
    reason=(
        "DEFECT-T01: InstanceSpec validates u >= n_nodes but not u >= 0, so a "
        "negative node index is accepted at creation (201). Submitting it later "
        "crashes the exact baseline with a negative bit shift (HTTP 500)."
    ),
)
def test_negative_node_index_is_rejected_at_creation(client, register):
    account = register()
    spec = {
        "problem": {"problem_class": "maxcut", "n_nodes": 3, "edges": [[-1, 0, 1.0]]},
        "candidate": {"qubits": 3, "depth": 2, "shots": 128},
    }
    response = _post_experiment(client, account["headers"], spec)
    assert response.status_code == 422, response.text


@requires_db
@pytest.mark.xfail(
    strict=True,
    reason=(
        "DEFECT-T02: ExperimentSpec.candidate is an unvalidated dict. Non-numeric "
        "'qubits'/'depth'/'shots' values are accepted at creation (201) and then "
        "raise ValueError inside build_evaluation during submit (HTTP 500)."
    ),
)
def test_candidate_configuration_types_are_validated_at_creation(client, register):
    account = register()
    spec = _approvable_spec(qubits="three", depth="deep", shots="many")
    response = _post_experiment(client, account["headers"], spec)
    assert response.status_code == 422, response.text


@requires_db
@pytest.mark.xfail(
    strict=True,
    reason=(
        "DEFECT-T03: no validation binds the candidate's qubit count to the graph "
        "size. A 5-node MaxCut instance with a 3-qubit candidate is accepted and "
        "can be approved, even though the circuit cannot represent the instance."
    ),
)
def test_candidate_qubit_count_matches_the_graph_size(client, register):
    account = register()
    spec = {
        "problem": {
            "problem_class": "maxcut",
            "n_nodes": 5,
            "edges": [[0, 1, 1.0], [1, 2, 1.0], [2, 3, 1.0], [3, 4, 1.0], [4, 0, 1.0]],
        },
        "candidate": {
            "qubits": 3,
            "depth": 2,
            "shots": 128,
            "backend": "aer_simulator",
            "cost_estimate": {"value": 0.0, "provenance": "estimated"},
            "runtime_estimate": {"value": 0.1, "provenance": "estimated"},
            "quality_estimate": {
                "value": 1.0,
                "provenance": "estimated",
                "ci95": [0.995, 1.0],
            },
        },
    }
    response = _post_experiment(client, account["headers"], spec)
    assert response.status_code == 422, response.text


# =========================================================================== #
# Integration: the decision contract through the real API
# =========================================================================== #


@requires_db
@pytest.mark.xfail(
    strict=True,
    reason=(
        "DEFECT-S05 (API path): a spec with a quality estimate but no cost or "
        "runtime estimate is APPROVED and queues a quantum job, because missing "
        "budget estimates skip the hard budget constraints."
    ),
)
def test_missing_budget_estimates_are_not_approved_by_the_api(client, register):
    account = register()
    spec = _approvable_spec()
    del spec["candidate"]["cost_estimate"]
    del spec["candidate"]["runtime_estimate"]
    created = _post_experiment(client, account["headers"], spec)
    assert created.status_code == 201
    experiment_id = created.json()["id"]

    submitted = client.post(
        f"/api/v1/experiments/{experiment_id}/submit", headers=account["headers"]
    )
    assert submitted.status_code == 200, submitted.text

    decision = client.get(
        f"/api/v1/experiments/{experiment_id}/decision", headers=account["headers"]
    ).json()
    assert decision["outcome"] != "APPROVED"
    jobs = client.get(
        f"/api/v1/experiments/{experiment_id}/jobs", headers=account["headers"]
    ).json()
    assert [j for j in jobs if j["type"] == "quantum"] == []


@requires_db
@pytest.mark.xfail(
    strict=True,
    reason=(
        "DEFECT-S08 (API path): supplying one user constraint replaces the platform "
        f"defaults, so a ${PLATFORM_MAX_COST_USD} platform cap is bypassed by a "
        "$99 cost estimate with a single soft user constraint and gets APPROVED."
    ),
)
def test_platform_budget_ceiling_cannot_be_bypassed_by_user_constraints(client, register):
    account = register()
    spec = _approvable_spec(
        cost_estimate={"value": 99.0, "provenance": "estimated"},
    )
    spec["constraints"] = [
        {"code": "MAX_COST", "kind": "budget", "severity": "soft", "limit": 0.0001}
    ]
    created = _post_experiment(client, account["headers"], spec)
    assert created.status_code == 201
    experiment_id = created.json()["id"]

    submitted = client.post(
        f"/api/v1/experiments/{experiment_id}/submit", headers=account["headers"]
    )
    assert submitted.status_code == 200, submitted.text

    decision = client.get(
        f"/api/v1/experiments/{experiment_id}/decision", headers=account["headers"]
    ).json()
    assert decision["outcome"] == "REJECTED"
    assert "E_BUDGET_COST" in decision["reason_codes"]


@requires_db
@pytest.mark.xfail(
    strict=True,
    reason=(
        "DEFECT-S06 (API path): a client-supplied quality_estimate with "
        "provenance='measured' bypasses the underpowered-evidence gate and is "
        "APPROVED despite a +/-10% confidence interval."
    ),
)
def test_client_cannot_label_an_estimate_as_measured_to_bypass_the_gate(client, register):
    account = register()
    spec = _approvable_spec(
        quality_estimate={
            "value": 1.1,
            "provenance": "measured",
            "ci95": [1.0, 1.2],
        }
    )
    created = _post_experiment(client, account["headers"], spec)
    assert created.status_code == 201
    experiment_id = created.json()["id"]

    submitted = client.post(
        f"/api/v1/experiments/{experiment_id}/submit", headers=account["headers"]
    )
    assert submitted.status_code == 200, submitted.text
    decision = client.get(
        f"/api/v1/experiments/{experiment_id}/decision", headers=account["headers"]
    ).json()
    assert decision["outcome"] != "APPROVED"


# =========================================================================== #
# Integration: tenant boundaries and healthy lifecycle paths
# =========================================================================== #


@requires_db
def test_cross_tenant_evidence_endpoints_return_404(client, register):
    owner = register()
    stranger = register()
    created = _post_experiment(client, owner["headers"], _approvable_spec())
    assert created.status_code == 201
    experiment_id = created.json()["id"]

    submitted = client.post(
        f"/api/v1/experiments/{experiment_id}/submit", headers=owner["headers"]
    )
    assert submitted.status_code == 200, submitted.text

    records = client.get(
        f"/api/v1/experiments/{experiment_id}/evidence", headers=owner["headers"]
    ).json()
    assert len(records) == 1
    evidence_id = records[0]["id"]

    assert (
        client.get(
            f"/api/v1/experiments/{experiment_id}/evidence/verify",
            headers=stranger["headers"],
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/api/v1/evidence/{evidence_id}", headers=stranger["headers"]
        ).status_code
        == 404
    )

    # The owner's evidence verifies over the API, and the record carries hashes.
    verified = client.get(
        f"/api/v1/experiments/{experiment_id}/evidence/verify",
        headers=owner["headers"],
    ).json()
    assert verified["verified"] is True
    assert verified["records_checked"] == 1


@requires_db
def test_assistant_rejects_empty_and_oversized_messages(client, register):
    account = register()
    conversation = client.post(
        "/api/v1/assistant/conversations", json={}, headers=account["headers"]
    )
    assert conversation.status_code == 201
    conversation_id = conversation.json()["id"]

    empty = client.post(
        f"/api/v1/assistant/conversations/{conversation_id}/messages",
        json={"content": ""},
        headers=account["headers"],
    )
    assert empty.status_code == 422

    oversized = client.post(
        f"/api/v1/assistant/conversations/{conversation_id}/messages",
        json={"content": "x" * 8001},
        headers=account["headers"],
    )
    assert oversized.status_code == 422


@requires_db
def test_artifact_versions_start_at_one_in_each_conversation(client, register):
    account = register()
    first_conversation = client.post(
        "/api/v1/assistant/conversations", json={}, headers=account["headers"]
    ).json()["id"]
    second_conversation = client.post(
        "/api/v1/assistant/conversations", json={}, headers=account["headers"]
    ).json()["id"]

    for conversation_id in (first_conversation, second_conversation):
        saved = client.post(
            f"/api/v1/assistant/conversations/{conversation_id}/artifacts",
            json={"source": "from qiskit import QuantumCircuit\n"},
            headers=account["headers"],
        )
        assert saved.status_code == 201, saved.text
        assert saved.json()["version"] == 1
        assert saved.json()["validation_status"] == "unvalidated"
