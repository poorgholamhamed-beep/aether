"""Security primitives: passwords and JWTs. No database needed."""

from __future__ import annotations

import uuid

import pytest

from app.core.security import (
    TokenError,
    create_access_token,
    create_refresh_token,
    decode_token,
    hash_password,
    verify_password,
)


def test_password_roundtrip():
    hashed = hash_password("correct horse battery")
    assert verify_password("correct horse battery", hashed)
    assert not verify_password("wrong password here", hashed)


def test_password_is_salted():
    assert hash_password("same password twice") != hash_password("same password twice")


def test_password_over_72_bytes_refused():
    with pytest.raises(ValueError):
        hash_password("x" * 73)


def test_verify_rejects_garbage_hash():
    assert not verify_password("anything", "not-a-bcrypt-hash")


def test_access_token_roundtrip():
    user_id, tenant_id = uuid.uuid4(), uuid.uuid4()
    token = create_access_token(user_id=user_id, tenant_id=tenant_id, role="owner")
    claims = decode_token(token)
    assert claims["sub"] == str(user_id)
    assert claims["tenant_id"] == str(tenant_id)
    assert claims["role"] == "owner"


def test_refresh_token_is_not_an_access_token():
    token = create_refresh_token(user_id=uuid.uuid4(), tenant_id=uuid.uuid4())
    with pytest.raises(TokenError):
        decode_token(token)  # expected_type defaults to access
    assert decode_token(token, expected_type="refresh")["type"] == "refresh"


def test_tampered_token_refused():
    token = create_access_token(user_id=uuid.uuid4(), tenant_id=uuid.uuid4(), role="viewer")
    head, payload, signature = token.split(".")
    forged = f"{head}.{payload}.{signature[:-3]}abc"
    with pytest.raises(TokenError):
        decode_token(forged)


def test_token_signed_with_another_secret_refused(monkeypatch):
    import jwt

    from app.core.config import settings

    token = jwt.encode(
        {"sub": str(uuid.uuid4()), "tenant_id": str(uuid.uuid4()), "type": "access"},
        "a-different-secret",
        algorithm=settings.jwt_algorithm,
    )
    with pytest.raises(TokenError):
        decode_token(token)


def test_token_without_tenant_claim_refused():
    import jwt

    from app.core.config import settings

    token = jwt.encode(
        {"sub": str(uuid.uuid4()), "type": "access"},
        settings.jwt_secret,
        algorithm=settings.jwt_algorithm,
    )
    with pytest.raises(TokenError):
        decode_token(token)
