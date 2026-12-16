"""Database-free tests for login ambiguity decisions."""
from __future__ import annotations

import uuid
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from app.api import auth
from app.schemas import LoginRequest


def _session_with_candidates(candidates):
    session = MagicMock()
    result = MagicMock()
    result.mappings.return_value.all.return_value = candidates
    session.execute.return_value = result
    return session


def _candidate(*, active: bool = True, password_hash: str = "matches"):
    return {
        "id": uuid.uuid4(),
        "tenant_id": uuid.uuid4(),
        "role": "owner",
        "hashed_password": password_hash,
        "is_active": active,
    }


def test_duplicate_active_password_matches_conflict_without_binding_or_tokens(monkeypatch):
    candidates = [_candidate(), _candidate()]
    session = _session_with_candidates(candidates)
    monkeypatch.setattr(auth, "clear_context", lambda _session: None)
    monkeypatch.setattr(auth, "verify_password", lambda _password, _stored: True)
    bind = MagicMock()
    issue_tokens = MagicMock()
    monkeypatch.setattr(auth, "bind_tenant", bind)
    monkeypatch.setattr(auth, "_token_pair", issue_tokens)

    with pytest.raises(HTTPException) as exc:
        auth.login(LoginRequest(email="same@example.com", password="shared password"), session)

    assert exc.value.status_code == 409
    assert exc.value.detail == "unable to authenticate with these credentials"
    bind.assert_not_called()
    issue_tokens.assert_not_called()
    session.add.assert_not_called()
    session.commit.assert_not_called()


def test_duplicate_email_with_no_password_match_is_unauthorized(monkeypatch):
    candidates = [_candidate(password_hash="wrong-one"), _candidate(password_hash="wrong-two")]
    session = _session_with_candidates(candidates)
    monkeypatch.setattr(auth, "clear_context", lambda _session: None)
    monkeypatch.setattr(auth, "verify_password", lambda _password, _stored: False)

    with pytest.raises(HTTPException) as exc:
        auth.login(LoginRequest(email="same@example.com", password="second password"), session)

    assert exc.value.status_code == 401
    assert exc.value.detail == "invalid email or password"
    session.add.assert_not_called()
    session.commit.assert_not_called()


def test_inactive_matching_candidates_are_not_ambiguous(monkeypatch):
    session = _session_with_candidates([_candidate(active=False), _candidate(active=False)])
    monkeypatch.setattr(auth, "clear_context", lambda _session: None)
    monkeypatch.setattr(auth, "verify_password", lambda _password, _stored: True)

    with pytest.raises(HTTPException) as exc:
        auth.login(LoginRequest(email="same@example.com", password="inactive password"), session)

    assert exc.value.status_code == 401
    assert exc.value.detail == "invalid email or password"
    session.add.assert_not_called()
    session.commit.assert_not_called()
