"""Production must refuse the secrets published in this repository, and must not print them while doing so."""

import re
from pathlib import Path

import pytest
from pydantic import Field, ValidationError, model_validator

from sendlo_shared.config import BaseServiceSettings, is_example_secret, reject_example_secrets

_REPO = Path(__file__).resolve().parents[2]
_SECRET_NAME = re.compile(
    r"^(JWT_SECRET_KEY|ADMIN_SERVICE_CREDENTIAL|TOKEN_ENCRYPTION_KEY|MINIO_SECRET_KEY|MINIO_ROOT_PASSWORD"
    r"|ADMIN_BOOTSTRAP_SECRET|[A-Z_]*(?:HMAC|SESSION)_SECRET|REVIEW_IP_HASH_SALT)=(.+)$",
    re.MULTILINE,
)


class _Settings(BaseServiceSettings):
    token_encryption_key: str = Field(default="unset", alias="TOKEN_ENCRYPTION_KEY")

    @model_validator(mode="after")
    def _check(self) -> "_Settings":
        reject_example_secrets(self, "jwt_secret_key", "admin_service_credential", "token_encryption_key")
        return self


def _settings(**overrides: str) -> _Settings:
    values = {"ENVIRONMENT": "production", "JWT_SECRET_KEY": "real-jwt", "ADMIN_SERVICE_CREDENTIAL": "real-credential"}
    return _Settings(_env_file=None, **{**values, **overrides})


def test_every_secret_in_the_example_files_is_recognised():
    found = [
        (path.parent.name, name, value.strip())
        for path in [_REPO / ".env.example", *_REPO.glob("*/.env.example")]
        for name, value in _SECRET_NAME.findall(path.read_text(encoding="utf-8"))
    ]
    assert len(found) >= 25, "the example files were not read"
    assert [(service, name) for service, name, value in found if not is_example_secret(value)] == []


def test_every_default_encryption_key_in_the_code_is_recognised():
    keys = {
        key
        for path in _REPO.glob("*-service/app/core/config.py")
        for key in re.findall(r'"([A-Za-z0-9_-]{43}=)"', path.read_text(encoding="utf-8"))
    }
    assert len(keys) >= 4
    assert [key for key in keys if not is_example_secret(key)] == []


@pytest.mark.parametrize("value", [None, "", "3n8kLPq7hR2xZs9tYv6bA1cD4eF0gH5iJ_wM8nQrT2o=", "a-generated-value"])
def test_other_values_are_accepted(value):
    assert not is_example_secret(value)


def test_the_error_names_every_variable_and_shows_no_value():
    real = "a-real-secret-that-must-stay-private"
    with pytest.raises(ValidationError) as error:
        _settings(JWT_SECRET_KEY="change-me-in-production", ADMIN_SERVICE_CREDENTIAL=real,
                  TOKEN_ENCRYPTION_KEY=" V4zTm4hgeHbLOGT26eR2t2PMhig0fKjBZO-w0nz-w1o= ")
    text = str(error.value)
    assert "JWT_SECRET_KEY, TOKEN_ENCRYPTION_KEY must not use" in text
    assert "ADMIN_SERVICE_CREDENTIAL" not in text
    for value in (real, "change-me-in-production", "V4zTm4"):
        assert value not in text


def test_an_unset_variable_counts_as_its_example_default():
    with pytest.raises(ValidationError, match="ADMIN_SERVICE_CREDENTIAL"):
        _Settings(_env_file=None, ENVIRONMENT="production", JWT_SECRET_KEY="real")


@pytest.mark.parametrize("environment", ["development", "test", "staging"])
def test_other_environments_keep_working_with_example_values(environment):
    settings = _settings(ENVIRONMENT=environment, JWT_SECRET_KEY="change-me-in-production")
    assert settings.environment == environment
