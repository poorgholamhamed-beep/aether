"""JWT secret configuration policy, isolated from API and database setup."""

from __future__ import annotations

import jwt
import pytest
from pydantic import ValidationError

from app.core.config import Settings


def test_production_rejects_secret_shorter_than_32_bytes():
    with pytest.raises(ValidationError, match="at least 32 bytes"):
        Settings(environment="production", jwt_secret="x" * 31)


def test_production_rejects_builtin_development_placeholder():
    with pytest.raises(ValidationError, match="development placeholder"):
        Settings(environment="prod", jwt_secret=Settings.DEVELOPMENT_JWT_SECRET)


@pytest.mark.parametrize("environment", ["development", "test"])
def test_development_and_test_secrets_round_trip(environment: str):
    config = Settings(environment=environment, jwt_secret="short-test-secret")
    token = jwt.encode({"sub": "user-1"}, config.jwt_secret, algorithm=config.jwt_algorithm)

    assert jwt.decode(token, config.jwt_secret, algorithms=[config.jwt_algorithm]) == {
        "sub": "user-1"
    }


def test_production_secret_at_least_32_bytes_round_trips():
    config = Settings(
        environment="production",
        jwt_secret="9f4b6d1c8a2e7f3051b6c9d4e0a3f728",
    )
    token = jwt.encode({"sub": "user-1"}, config.jwt_secret, algorithm=config.jwt_algorithm)

    assert jwt.decode(token, config.jwt_secret, algorithms=[config.jwt_algorithm]) == {
        "sub": "user-1"
    }


def test_production_length_counts_utf8_bytes():
    with pytest.raises(ValidationError, match="at least 32 bytes"):
        Settings(environment="production", jwt_secret="é" * 15)
