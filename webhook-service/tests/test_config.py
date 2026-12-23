"""Production guard for the Meta webhook secrets (`Settings._require_production_meta_secrets`). Pure settings
construction: no database, Redis or RabbitMQ."""

import pytest
from pydantic import ValidationError

from app.core.config import Settings

REAL_SECRET = "0f1e2d3c4b5a69788796a5b4c3d2e1f0"
REAL_TOKEN = "a-long-random-verify-token"


def _settings(**overrides) -> Settings:
    values = {"ENVIRONMENT": "production", "META_APP_SECRET": REAL_SECRET, "META_VERIFY_TOKEN": REAL_TOKEN}
    return Settings(_env_file=None, **{**values, **overrides})


@pytest.mark.parametrize("value", ["", "   ", "change-me", "Change-Me-In-Production", "local-dev-meta-app-secret"])
def test_production_rejects_missing_or_placeholder_app_secret(value):
    with pytest.raises(ValidationError, match="META_APP_SECRET"):
        _settings(META_APP_SECRET=value)


def test_production_rejects_app_secret_left_at_its_default(monkeypatch):
    monkeypatch.delenv("META_APP_SECRET", raising=False)
    with pytest.raises(ValidationError, match="META_APP_SECRET"):
        Settings(_env_file=None, ENVIRONMENT="production", META_VERIFY_TOKEN=REAL_TOKEN)


@pytest.mark.parametrize("value", ["", "change-me", "local-dev-meta-verify-token", "short-token", "x" * 15])
def test_production_rejects_default_or_short_verify_token(value):
    with pytest.raises(ValidationError, match="META_VERIFY_TOKEN"):
        _settings(META_VERIFY_TOKEN=value)


def test_production_accepts_real_values():
    settings = _settings()
    assert settings.meta_app_secret == REAL_SECRET
    assert settings.meta_verify_token == REAL_TOKEN


@pytest.mark.parametrize("environment", ["development", "test", "staging"])
def test_other_environments_keep_working_with_defaults(environment):
    settings = _settings(ENVIRONMENT=environment, META_APP_SECRET="", META_VERIFY_TOKEN="change-me")
    assert settings.environment == environment


def test_start_up_error_never_contains_a_configured_value():
    with pytest.raises(ValidationError) as caught:
        _settings(META_VERIFY_TOKEN="tiny-secret")
    assert "tiny-secret" not in str(caught.value)
    assert REAL_SECRET not in str(caught.value)
