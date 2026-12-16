"""Tenant consent gates for external assistant-provider requests.

These API tests run with the real tenant-scoped database and replace only the
retriever/provider boundary, so they exercise consent persistence, routing and
payload construction without activating a real advisor or model.
"""
from __future__ import annotations

import uuid

from app.core.security import decode_token
from app.services.retrieval import Passage
from tests.conftest import requires_db


def _conversation(client, headers):
    response = client.post("/api/v1/assistant/conversations", json={"title": "Consent test"}, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def test_provider_client_gate_defaults_to_no_consent_without_database(monkeypatch):
    import app.api.assistant as assistant_api

    class Result:
        def __init__(self, value):
            self.value = value

        def scalar_one_or_none(self):
            return self.value

    class Session:
        def __init__(self, consent):
            self.consent = consent

        def execute(self, _statement):
            return Result(self.consent)

    provider = object()
    created = []
    monkeypatch.setattr(assistant_api, "_model_client", lambda: created.append(True) or provider)

    assert assistant_api._consented_model_client(Session(None), uuid.uuid4()) is None
    assert created == []
    assert assistant_api._consented_model_client(Session(False), uuid.uuid4()) is None
    assert created == []
    assert assistant_api._consented_model_client(Session(True), uuid.uuid4()) is provider
    assert created == [True]


@requires_db
def test_no_consent_never_creates_or_calls_external_provider(client, register, monkeypatch):
    import app.api.assistant as assistant_api

    account = register()
    conversation_id = _conversation(client, account["headers"])
    calls = []
    monkeypatch.setattr(assistant_api, "_model_client", lambda: calls.append("called"))
    monkeypatch.setattr(
        assistant_api, "retrieve",
        lambda session, tenant_id, query, limit: [Passage("tenant-doc", "v1", 1, "Aer simulator uses seed_simulator.", 1.0)],
    )

    status = client.get("/api/v1/assistant/provider-consent", headers=account["headers"])
    response = client.post(
        f"/api/v1/assistant/conversations/{conversation_id}/messages",
        json={"content": "How does Aer simulator use seed_simulator?"},
        headers=account["headers"],
    )

    assert status.status_code == 200 and status.json() == {"enabled": False}
    assert response.status_code == 201, response.text
    assert calls == []
    assert response.json()["generated_by"] == "extractive"


@requires_db
def test_opted_in_payload_contains_only_question_and_retrieved_passage_data(client, register, monkeypatch):
    import app.api.assistant as assistant_api

    account = register()
    conversation_id = _conversation(client, account["headers"])
    captured = []

    class Completion:
        choices = [type("Choice", (), {"message": type("Message", (), {"content": "Use seed_simulator for reproducibility [1]."})()})()]

    class Completions:
        def create(self, **kwargs):
            captured.append(kwargs)
            return Completion()

    client_stub = type("Client", (), {"chat": type("Chat", (), {"completions": Completions()})(), "_aether_model": "test-stub"})()
    monkeypatch.setattr(assistant_api, "_model_client", lambda: client_stub)
    passage = Passage("public-doc", "v1", 4, "Aer simulator uses seed_simulator for deterministic results.", 1.0)
    monkeypatch.setattr(assistant_api, "retrieve", lambda session, tenant_id, query, limit: [passage])

    grant = client.put("/api/v1/assistant/provider-consent", json={"enabled": True}, headers=account["headers"])
    assert grant.status_code == 200 and grant.json() == {"enabled": True}
    response = client.post(
        f"/api/v1/assistant/conversations/{conversation_id}/messages",
        json={"content": "How does Aer simulator use seed_simulator?"},
        headers=account["headers"],
    )
    assert response.status_code == 201, response.text
    assert len(captured) == 1
    messages = captured[0]["messages"]
    payload = "\n".join(message["content"] for message in messages)
    assert "How does Aer simulator use seed_simulator?" in payload
    assert passage.content in payload and passage.source in payload
    tenant_id = decode_token(account["tokens"]["access_token"])["tenant_id"]
    assert tenant_id not in payload
    assert "Authorization" not in payload and "api_key" not in payload
    assert response.json()["generated_by"] == "model"


@requires_db
def test_each_tenant_provider_payload_contains_only_its_retrieved_evidence(client, register, monkeypatch):
    import app.api.assistant as assistant_api

    first, second = register(), register()
    first_conversation = _conversation(client, first["headers"])
    second_conversation = _conversation(client, second["headers"])
    payloads = []

    class Completion:
        choices = [type("Choice", (), {"message": type("Message", (), {"content": "Evidence confirms this result [1]."})()})()]

    class Completions:
        def create(self, **kwargs):
            payloads.append("\n".join(m["content"] for m in kwargs["messages"]))
            return Completion()

    stub = type("Client", (), {"chat": type("Chat", (), {"completions": Completions()})(), "_aether_model": "test-stub"})()
    monkeypatch.setattr(assistant_api, "_model_client", lambda: stub)
    first_tenant = uuid.UUID(decode_token(first["tokens"]["access_token"])["tenant_id"])
    second_tenant = uuid.UUID(decode_token(second["tokens"]["access_token"])["tenant_id"])
    passage_by_tenant = {
        first_tenant: Passage("evidence:first", "v1", 1, "TENANT_ALPHA_PRIVATE evidence marker.", 1.0, "evidence"),
        second_tenant: Passage("evidence:second", "v1", 1, "TENANT_BETA_PRIVATE evidence marker.", 1.0, "evidence"),
    }
    observed_tenants = []

    def tenant_retrieve(session, tenant_id, query, limit):
        observed_tenants.append(tenant_id)
        return [passage_by_tenant[tenant_id]]

    monkeypatch.setattr(assistant_api, "retrieve", tenant_retrieve)
    for account, conversation_id in ((first, first_conversation), (second, second_conversation)):
        consent = client.put("/api/v1/assistant/provider-consent", json={"enabled": True}, headers=account["headers"])
        assert consent.status_code == 200
        response = client.post(
            f"/api/v1/assistant/conversations/{conversation_id}/messages",
            json={"content": "Explain this evidence marker."}, headers=account["headers"],
        )
        assert response.status_code == 201, response.text

    assert observed_tenants == [first_tenant, second_tenant]
    assert len(payloads) == 2
    assert "TENANT_ALPHA_PRIVATE" in payloads[0] and "TENANT_BETA_PRIVATE" not in payloads[0]
    assert "TENANT_BETA_PRIVATE" in payloads[1] and "TENANT_ALPHA_PRIVATE" not in payloads[1]
