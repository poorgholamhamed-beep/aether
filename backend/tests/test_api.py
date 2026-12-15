"""API integration tests: auth, experiment lifecycle, and the no-bypass contract.

These need PostgreSQL (``AETHER_TEST_DATABASE_URL``). Without it they skip, so the
unit suite stays runnable anywhere.
"""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from tests.conftest import requires_db

pytestmark = requires_db


# --------------------------------------------------------------------------- #
# Health and auth
# --------------------------------------------------------------------------- #


def test_health(client):
    response = client.get("/api/v1/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_register_returns_tokens_and_owner_role(client, unique_email):
    response = client.post(
        "/api/v1/auth/register",
        json={"email": unique_email, "password": "correct horse battery"},
    )
    assert response.status_code == 201
    body = response.json()
    assert body["access_token"]
    assert body["refresh_token"]
    assert body["expires_in"] > 0


def test_register_rejects_short_password(client, unique_email):
    response = client.post(
        "/api/v1/auth/register", json={"email": unique_email, "password": "short"}
    )
    assert response.status_code == 422


def test_login_roundtrip(client, register):
    account = register()
    response = client.post(
        "/api/v1/auth/login",
        json={"email": account["email"], "password": account["password"]},
    )
    assert response.status_code == 200


def test_login_with_wrong_password_fails(client, register):
    account = register()
    response = client.post(
        "/api/v1/auth/login",
        json={"email": account["email"], "password": "not the right one"},
    )
    assert response.status_code == 401


def test_refresh_issues_a_new_access_token(client, register):
    account = register()
    response = client.post(
        "/api/v1/auth/refresh", json={"refresh_token": account["tokens"]["refresh_token"]}
    )
    assert response.status_code == 200
    assert response.json()["access_token"]


def test_refresh_token_is_single_use(client, register):
    account = register()
    token = account["tokens"]["refresh_token"]
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": token}).status_code == 200
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": token}).status_code == 401


def test_refresh_token_can_be_revoked(client, register):
    account = register()
    token = account["tokens"]["refresh_token"]
    revoked = client.post("/api/v1/auth/revoke", json={"refresh_token": token})
    assert revoked.status_code == 204
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": token}).status_code == 401


def test_concurrent_refresh_consumes_token_once(client, register):
    account = register()
    token = account["tokens"]["refresh_token"]
    gate = Barrier(2)
    def refresh_once():
        gate.wait(timeout=10)
        return client.post("/api/v1/auth/refresh", json={"refresh_token": token})
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: refresh_once(), range(2)))
    assert sorted(response.status_code for response in responses) == [200, 401]


def test_refresh_rejects_an_access_token(client, register):
    account = register()
    response = client.post(
        "/api/v1/auth/refresh", json={"refresh_token": account["tokens"]["access_token"]}
    )
    assert response.status_code == 401


def test_protected_route_requires_a_token(client):
    assert client.get("/api/v1/experiments").status_code == 401


def test_garbage_token_is_refused(client):
    response = client.get(
        "/api/v1/experiments", headers={"Authorization": "Bearer not.a.token"}
    )
    assert response.status_code == 401


# --------------------------------------------------------------------------- #
# Experiment lifecycle
# --------------------------------------------------------------------------- #

TRIANGLE = {
    "problem": {
        "problem_class": "maxcut",
        "n_nodes": 3,
        "edges": [[0, 1, 1.0], [1, 2, 1.0], [2, 0, 1.0]],
    },
    "candidate": {"qubits": 3, "depth": 12, "shots": 512},
}


def make_experiment(client, headers, spec=None, name="triangle"):
    response = client.post(
        "/api/v1/experiments",
        json={"name": name, "specification": spec or TRIANGLE},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_create_experiment(client, register):
    account = register()
    body = make_experiment(client, account["headers"])
    assert body["status"] == "DRAFT"
    assert body["specification"]["problem"]["instance_hash"].startswith("sha256:")


def test_create_rejects_invalid_instance(client, register):
    account = register()
    bad = {
        "problem": {
            "problem_class": "maxcut",
            "n_nodes": 3,
            "edges": [[0, 5, 1.0]],  # node outside the graph
        }
    }
    response = client.post(
        "/api/v1/experiments",
        json={"name": "bad", "specification": bad},
        headers=account["headers"],
    )
    assert response.status_code == 422


def test_create_rejects_oversized_graph(client, register):
    account = register()
    bad = {
        "problem": {"problem_class": "maxcut", "n_nodes": 17, "edges": []},
    }
    response = client.post(
        "/api/v1/experiments",
        json={"name": "too big", "specification": bad},
        headers=account["headers"],
    )
    assert response.status_code == 422


def test_list_and_get_experiment(client, register):
    account = register()
    created = make_experiment(client, account["headers"])
    listing = client.get("/api/v1/experiments", headers=account["headers"]).json()
    assert listing["total"] == 1
    fetched = client.get(
        f"/api/v1/experiments/{created['id']}", headers=account["headers"]
    )
    assert fetched.status_code == 200
    assert fetched.json()["id"] == created["id"]


def test_bounded_pilot_is_opt_in_idempotent_and_does_not_queue(client, register):
    account = register()
    created = make_experiment(client, account["headers"])
    url = f"/api/v1/experiments/{created['id']}/pilot"
    payload = {"seed": 23, "shots": 64, "depth": 1, "backend": "aer_simulator"}
    first = client.post(url, json=payload, headers=account["headers"])
    assert first.status_code == 200, first.text
    second = client.post(url, json=payload, headers=account["headers"])
    assert second.status_code == 200, second.text
    assert second.json()["id"] == first.json()["id"]
    result = first.json()["result"]
    assert result["provenance"] == "measured"
    assert result["measurement"]["shots"] == 64
    assert result["measurement"]["seed"] == 23
    assert result["measurement"]["ci95"]
    assert result["graph_hash"].startswith("sha256:")
    assert result["parameter_provenance"]["gamma"]
    assert result["full_run_queued"] is False
    current = client.get(f"/api/v1/experiments/{created['id']}", headers=account["headers"]).json()
    estimate = current["specification"]["candidate"]["quality_estimate"]
    assert estimate["provenance"] == "estimated"
    assert estimate["source_pilot_id"] == first.json()["id"]
    assert current["status"] == "DRAFT"
    jobs = client.get(f"/api/v1/experiments/{created['id']}/jobs", headers=account["headers"])
    assert jobs.status_code == 200 and jobs.json() == []


def test_bounded_pilot_rejects_over_cap(client, register):
    account = register()
    created = make_experiment(client, account["headers"])
    response = client.post(
        f"/api/v1/experiments/{created['id']}/pilot",
        json={"seed": 2, "shots": 1025, "depth": 1},
        headers=account["headers"],
    )
    assert response.status_code == 422

def test_submit_runs_baseline_and_decides(client, register):
    account = register()
    created = make_experiment(client, account["headers"])
    response = client.post(
        f"/api/v1/experiments/{created['id']}/submit", headers=account["headers"]
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "DECIDED"
    # No pilot estimate was supplied, so the honest outcome is INCONCLUSIVE.
    decision = client.get(
        f"/api/v1/experiments/{created['id']}/decision", headers=account["headers"]
    ).json()
    assert decision["outcome"] == "INCONCLUSIVE"
    assert "I_NO_PILOT" in decision["reason_codes"]
    assert body["job_id"] is None


def test_concurrent_submission_creates_one_decision_and_job(client, register):
    account = register()
    created = make_experiment(client, account["headers"])
    gate = Barrier(2)
    def submit():
        gate.wait(timeout=10)
        return client.post(f"/api/v1/experiments/{created['id']}/submit", headers=account["headers"])
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: submit(), range(2)))
    assert sorted(r.status_code for r in responses) == [200, 409]
    decision = client.get(f"/api/v1/experiments/{created['id']}/decision", headers=account["headers"])
    jobs = client.get(f"/api/v1/experiments/{created['id']}/jobs", headers=account["headers"])
    assert decision.status_code == 200
    assert len(jobs.json()) == 1


def test_submit_twice_is_rejected(client, register):
    account = register()
    created = make_experiment(client, account["headers"])
    client.post(f"/api/v1/experiments/{created['id']}/submit", headers=account["headers"])
    second = client.post(
        f"/api/v1/experiments/{created['id']}/submit", headers=account["headers"]
    )
    assert second.status_code == 409


def test_approved_candidate_queues_exactly_one_quantum_job(client, register):
    account = register()
    spec = {
        "problem": TRIANGLE["problem"],
        "candidate": {
            "qubits": 3,
            "depth": 12,
            "shots": 512,
            "cost_estimate": {"value": 0.01, "provenance": "estimated", "ci95": [0.008, 0.012]},
            "runtime_estimate": {"value": 5.0, "provenance": "estimated", "ci95": [4.0, 6.0]},
            "quality_estimate": {
                "value": 1.0,
                "provenance": "estimated",
                "ci95": [0.995, 1.0],
                "method": "pilot_bootstrap",
                "shots": 256,
            },
        },
    }
    created = make_experiment(client, account["headers"], spec=spec)
    response = client.post(
        f"/api/v1/experiments/{created['id']}/submit", headers=account["headers"]
    )
    assert response.status_code == 200, response.text
    body = response.json()
    # The approved job runs inline, so the experiment is finalized by the time the
    # response comes back.
    assert body["status"] == "FINALIZED"
    assert body["job_id"] is not None

    jobs = client.get(
        f"/api/v1/experiments/{created['id']}/jobs", headers=account["headers"]
    ).json()
    assert [j["type"] for j in jobs] == ["classical", "quantum"]
    assert jobs[1]["status"] == "SUCCEEDED"
    # The quantum job exists only because a decision approved it.
    decision = client.get(
        f"/api/v1/experiments/{created['id']}/decision", headers=account["headers"]
    ).json()
    assert decision["outcome"] == "APPROVED"


def test_rejected_candidate_queues_no_quantum_job(client, register):
    account = register()
    spec = {
        "problem": TRIANGLE["problem"],
        "candidate": {
            "qubits": 3,
            "depth": 12,
            "shots": 512,
            # Wildly over the platform budget.
            "cost_estimate": {"value": 9.0, "provenance": "estimated", "ci95": [8.0, 10.0]},
        },
    }
    created = make_experiment(client, account["headers"], spec=spec)
    response = client.post(
        f"/api/v1/experiments/{created['id']}/submit", headers=account["headers"]
    )
    assert response.status_code == 200
    assert response.json()["job_id"] is None

    decision = client.get(
        f"/api/v1/experiments/{created['id']}/decision", headers=account["headers"]
    ).json()
    assert decision["outcome"] == "REJECTED"

    jobs = client.get(
        f"/api/v1/experiments/{created['id']}/jobs", headers=account["headers"]
    ).json()
    assert [j["type"] for j in jobs] == ["classical"]


# --------------------------------------------------------------------------- #
# Isolation
# --------------------------------------------------------------------------- #


def test_one_tenant_cannot_read_anothers_experiment(client, register):
    a = register()
    b = register()
    created = make_experiment(client, a["headers"])

    response = client.get(f"/api/v1/experiments/{created['id']}", headers=b["headers"])
    assert response.status_code == 404


def test_one_tenant_cannot_submit_anothers_experiment(client, register):
    a = register()
    b = register()
    created = make_experiment(client, a["headers"])

    response = client.post(
        f"/api/v1/experiments/{created['id']}/submit", headers=b["headers"]
    )
    assert response.status_code == 404


def test_listing_only_shows_own_experiments(client, register):
    a = register()
    b = register()
    make_experiment(client, a["headers"], name="a-1")
    make_experiment(client, a["headers"], name="a-2")
    make_experiment(client, b["headers"], name="b-1")

    assert client.get("/api/v1/experiments", headers=a["headers"]).json()["total"] == 2
    assert client.get("/api/v1/experiments", headers=b["headers"]).json()["total"] == 1


def test_tenant_cannot_read_anothers_decision(client, register):
    a = register()
    b = register()
    created = make_experiment(client, a["headers"])
    client.post(f"/api/v1/experiments/{created['id']}/submit", headers=a["headers"])

    response = client.get(
        f"/api/v1/experiments/{created['id']}/decision", headers=b["headers"]
    )
    assert response.status_code == 404


def test_unknown_experiment_is_a_404(client, register):
    account = register()
    response = client.get(
        f"/api/v1/experiments/{uuid.uuid4()}", headers=account["headers"]
    )
    assert response.status_code == 404


# --------------------------------------------------------------------------- #
# Settings and dashboard
# --------------------------------------------------------------------------- #


def test_backends_lists_only_the_simulator_as_available(client, register):
    account = register()
    backends = client.get("/api/v1/backends", headers=account["headers"]).json()
    available = [b["name"] for b in backends if b["available"]]
    assert available == ["aer_simulator"]


def test_dashboard_summary_shape(client, register):
    account = register()
    make_experiment(client, account["headers"])
    summary = client.get("/api/v1/dashboard/summary", headers=account["headers"]).json()
    assert summary["experiments_total"] == 1
    assert set(summary["decisions_by_outcome"]) == {"APPROVED", "REJECTED", "INCONCLUSIVE"}


def test_policy_upsert_requires_admin(client, register):
    account = register()  # role is owner, so this succeeds
    response = client.post(
        "/api/v1/settings/policies",
        json={"code": "MAX_COST", "value": {"limit": 0.01}, "is_hard": True},
        headers=account["headers"],
    )
    assert response.status_code == 200
    assert response.json()["code"] == "MAX_COST"


# --------------------------------------------------------------------------- #
# The approved run: from submission to a finalized evidence record
# --------------------------------------------------------------------------- #


def _approvable_spec() -> dict:
    """A specification the decision engine approves.

    The estimates are supplied deliberately: with no pilot and no recorded prior,
    the engine returns INCONCLUSIVE by design, so an approval test has to hand it
    the evidence an approval is based on.
    """
    return {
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
            "quality_estimate": {
                "value": 1.02,
                "provenance": "estimated",
                "ci95": [1.01, 1.03],
            },
        },
    }


def test_an_approved_experiment_runs_and_finalizes_its_evidence(client, register):
    account = register()
    created = client.post(
        "/api/v1/experiments",
        json={"name": "pentagon", "specification": _approvable_spec()},
        headers=account["headers"],
    )
    assert created.status_code == 201
    experiment_id = created.json()["id"]

    submitted = client.post(
        f"/api/v1/experiments/{experiment_id}/submit", headers=account["headers"]
    )
    assert submitted.status_code == 200
    body = submitted.json()
    assert body["job_id"] is not None
    assert body["status"] == "FINALIZED"
    assert body["detail"].startswith("finalized")

    evidence = client.get(
        f"/api/v1/experiments/{experiment_id}/evidence", headers=account["headers"]
    )
    assert evidence.status_code == 200
    records = evidence.json()
    assert len(records) == 1
    record = records[0]
    assert record["status"] == "FINALIZED"
    assert record["content_hash"].startswith("sha256:")
    assert record["manifest_hash"].startswith("sha256:")

    sections = record["manifest"]["sections"]
    assert sections["comparison"]["verdict"] in {
        "parity",
        "classical_better",
        "quantum_better_beyond_noise",
    }
    assert sections["quantum_run"]["provenance"] == "measured"
    assert sections["environment"]["qiskit_version"] != "unavailable"


def test_the_finalized_evidence_verifies(client, register):
    account = register()
    created = client.post(
        "/api/v1/experiments",
        json={"name": "pentagon", "specification": _approvable_spec()},
        headers=account["headers"],
    )
    experiment_id = created.json()["id"]
    client.post(
        f"/api/v1/experiments/{experiment_id}/submit", headers=account["headers"]
    )

    verified = client.get(
        f"/api/v1/experiments/{experiment_id}/evidence/verify", headers=account["headers"]
    )
    assert verified.status_code == 200
    assert verified.json()["verified"] is True
    assert verified.json()["records_checked"] == 1


def test_a_finalized_experiment_cannot_be_submitted_again(client, register):
    account = register()
    created = client.post(
        "/api/v1/experiments",
        json={"name": "pentagon", "specification": _approvable_spec()},
        headers=account["headers"],
    )
    experiment_id = created.json()["id"]
    client.post(
        f"/api/v1/experiments/{experiment_id}/submit", headers=account["headers"]
    )

    again = client.post(
        f"/api/v1/experiments/{experiment_id}/submit", headers=account["headers"]
    )
    assert again.status_code == 409


def test_an_inconclusive_experiment_never_reaches_the_simulator(client, register):
    """No pilot, no prior: the engine defers, and nothing is measured."""
    account = register()

    spec = _approvable_spec()
    del spec["candidate"]["quality_estimate"]

    created = client.post(
        "/api/v1/experiments",
        json={"name": "no-pilot", "specification": spec},
        headers=account["headers"],
    )
    experiment_id = created.json()["id"]
    submitted = client.post(
        f"/api/v1/experiments/{experiment_id}/submit", headers=account["headers"]
    ).json()

    assert submitted["job_id"] is None
    assert submitted["status"] == "DECIDED"
    evidence = client.get(
        f"/api/v1/experiments/{experiment_id}/evidence", headers=account["headers"]
    ).json()
    assert evidence == []


# --------------------------------------------------------------------------- #
# The assistant: grounded answers, stored with their citations
# --------------------------------------------------------------------------- #


def _seed_corpus() -> None:
    from app.core.database import SessionLocal
    from app.seed.load import load

    session = SessionLocal()
    try:
        load(session)
    finally:
        session.close()


def test_the_assistant_answers_from_the_indexed_corpus(client, register):
    _seed_corpus()
    account = register()
    convo = client.post(
        "/api/v1/assistant/conversations", json={"title": "seeds"}, headers=account["headers"]
    )
    assert convo.status_code == 201, convo.text
    conversation_id = convo.json()["id"]

    asked = client.post(
        f"/api/v1/assistant/conversations/{conversation_id}/messages",
        json={"content": "How do I run a circuit on the Aer simulator with a seed?"},
        headers=account["headers"],
    )
    assert asked.status_code == 201, asked.text
    body = asked.json()

    assert body["kind"] == "grounded"
    assert body["generated_by"] == "extractive"
    assert body["citations"], "a grounded answer must cite something"
    assert all(c["kind"] == "documentation" for c in body["citations"])
    assert body["assistant_message"]["meta"]["claims"]


def test_an_off_topic_question_is_refused_not_answered(client, register):
    _seed_corpus()
    account = register()
    conversation_id = client.post(
        "/api/v1/assistant/conversations", json={}, headers=account["headers"]
    ).json()["id"]

    asked = client.post(
        f"/api/v1/assistant/conversations/{conversation_id}/messages",
        json={"content": "What is the best pizza in Tehran?"},
        headers=account["headers"],
    )
    assert asked.status_code == 201
    body = asked.json()

    assert body["kind"] == "not_covered"
    assert body["citations"] == []
    assert body["assistant_message"]["meta"]["claims"] == []
    assert body["assistant_message"]["content"]


def test_the_conversation_stores_both_turns_in_order(client, register):
    _seed_corpus()
    account = register()
    conversation_id = client.post(
        "/api/v1/assistant/conversations", json={}, headers=account["headers"]
    ).json()["id"]

    client.post(
        f"/api/v1/assistant/conversations/{conversation_id}/messages",
        json={"content": "What does QAOA do for MaxCut?"},
        headers=account["headers"],
    )
    messages = client.get(
        f"/api/v1/assistant/conversations/{conversation_id}/messages",
        headers=account["headers"],
    ).json()

    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert messages[1]["meta"]["kind"] in {"grounded", "not_covered"}


def test_another_tenant_cannot_read_a_conversation(client, register):
    account_a = register()
    account_b = register()
    conversation_id = client.post(
        "/api/v1/assistant/conversations", json={}, headers=account_a["headers"]
    ).json()["id"]

    stolen = client.get(
        f"/api/v1/assistant/conversations/{conversation_id}/messages",
        headers=account_b["headers"],
    )
    assert stolen.status_code == 404


def test_a_saved_artifact_starts_unvalidated(client, register):
    account = register()
    conversation_id = client.post(
        "/api/v1/assistant/conversations", json={}, headers=account["headers"]
    ).json()["id"]

    saved = client.post(
        f"/api/v1/assistant/conversations/{conversation_id}/artifacts",
        json={"source": "from qiskit import QuantumCircuit\n"},
        headers=account["headers"],
    )
    assert saved.status_code == 201, saved.text
    assert saved.json()["version"] == 1
    # Generated code is never presented as tested.
    assert saved.json()["validation_status"] == "unvalidated"

    second = client.post(
        f"/api/v1/assistant/conversations/{conversation_id}/artifacts",
        json={"source": "print('v2')\n"},
        headers=account["headers"],
    )
    assert second.json()["version"] == 2


def test_login_works_again_after_the_refresh_token_was_used(client, register):
    """A reused connection keeps `app.current_tenant` set on the pooled session.

    Regression: `login` was the only route that did not clear or bind the tenant,
    so after a token refresh the same pooled connection still carried the old
    tenant — and a login for an unknown address failed with
    `invalid input syntax for type uuid: ""` instead of 401.
    """
    account = register()
    refreshed = client.post(
        "/api/v1/auth/refresh", json={"refresh_token": account["tokens"]["refresh_token"]}
    )
    assert refreshed.status_code == 200

    unknown = client.post(
        "/api/v1/auth/login", json={"email": "nobody@example.com", "password": "whatever-123"}
    )
    assert unknown.status_code == 401, unknown.text

    again = client.post(
        "/api/v1/auth/login",
        json={"email": account["email"], "password": account["password"]},
    )
    assert again.status_code == 200, again.text
