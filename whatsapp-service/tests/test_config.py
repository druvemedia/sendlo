"""Tests for WA-0's production secret guard
(`Settings._reject_production_placeholder_secrets`).

Pure `Settings` construction — no database/Redis/RabbitMQ needed, unlike
most of this service's other tests (which run against the real migrated
schema per `conftest.py`).
"""

import pytest
from pydantic import ValidationError

from app.core.config import Settings

_REAL_FERNET_KEY = "3n8kLPq7hR2xZs9tYv6bA1cD4eF0gH5iJ_wM8nQrT2o="
_REAL_JWT_SECRET = "a-real-per-environment-jwt-secret"
_REAL_ADMIN_CREDENTIAL = "a-real-per-environment-admin-credential"


def _settings(**overrides) -> Settings:
    defaults = {
        "ENVIRONMENT": "production",
        "TOKEN_ENCRYPTION_KEY": _REAL_FERNET_KEY,
        "JWT_SECRET_KEY": _REAL_JWT_SECRET,
        "ADMIN_SERVICE_CREDENTIAL": _REAL_ADMIN_CREDENTIAL,
    }
    defaults.update(overrides)
    return Settings(**defaults)


def test_production_rejects_default_fernet_key():
    with pytest.raises(ValidationError, match="TOKEN_ENCRYPTION_KEY"):
        _settings(TOKEN_ENCRYPTION_KEY="zG7fngzMLBI65kNF5tXLVNHZtJBABdzeoGJc_SiLax0=")


def test_start_up_error_never_contains_a_configured_value():
    with pytest.raises(ValidationError) as caught:
        _settings(JWT_SECRET_KEY="change-me-in-production")
    assert "input_value" not in str(caught.value)  # Pydantic's echo of everything it was given


def test_production_rejects_placeholder_jwt_secret():
    with pytest.raises(ValidationError, match="JWT_SECRET_KEY"):
        _settings(JWT_SECRET_KEY="change-me-in-production")


@pytest.mark.parametrize(
    "placeholder",
    [
        # shared-lib's own code-level default for admin_service_credential
        "change-me-in-production",
        # whatsapp-service's own .env.example value
        "admin-service-dev-credential-change-me-2026",
    ],
)
def test_production_rejects_known_placeholder_admin_credentials(placeholder):
    with pytest.raises(ValidationError, match="ADMIN_SERVICE_CREDENTIAL"):
        _settings(ADMIN_SERVICE_CREDENTIAL=placeholder)


def test_production_accepts_real_looking_secrets():
    settings = _settings()
    assert settings.token_encryption_key == _REAL_FERNET_KEY
    assert settings.jwt_secret_key == _REAL_JWT_SECRET
    assert settings.admin_service_credential == _REAL_ADMIN_CREDENTIAL


@pytest.mark.parametrize("environment", ["development", "test", "staging"])
def test_non_production_environments_accept_the_existing_dev_defaults(environment):
    """The guard must never make local dev/CI harder — every non-production
    environment keeps working with exactly the placeholder values
    `.env.example` ships today."""
    settings = Settings(
        ENVIRONMENT=environment,
        TOKEN_ENCRYPTION_KEY="zG7fngzMLBI65kNF5tXLVNHZtJBABdzeoGJc_SiLax0=",
        JWT_SECRET_KEY="change-me-in-production",
        ADMIN_SERVICE_CREDENTIAL="admin-service-dev-credential-change-me-2026",
    )
    assert settings.environment == environment


@pytest.mark.parametrize(
    "values",
    [{"META_APP_ID": "123"}, {"META_APP_SECRET": "s3cret-value"}, {"META_APP_ID": "abc", "META_APP_SECRET": "s3cret-value"}],
)
def test_the_meta_app_must_be_complete_and_numeric(values):
    with pytest.raises(ValidationError, match="META_APP_ID") as caught:
        Settings(**values)
    assert "s3cret-value" not in str(caught.value)


def test_the_meta_app_is_optional():
    assert Settings(META_APP_ID="", META_APP_SECRET="").meta_app_id == ""
    assert Settings(META_APP_ID="123", META_APP_SECRET="x").meta_app_id == "123"
