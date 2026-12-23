"""Production refuses to start with the secrets published in this repository. The rules themselves are tested in
`shared-lib/tests/test_example_secrets.py`; this checks which variables gmb-service covers."""

import pytest
from pydantic import ValidationError

from app.core.config import Settings

_REAL = {
    "JWT_SECRET_KEY": "generated-jwt-secret",
    "ADMIN_SERVICE_CREDENTIAL": "generated-admin-credential",
    "TOKEN_ENCRYPTION_KEY": "3n8kLPq7hR2xZs9tYv6bA1cD4eF0gH5iJ_wM8nQrT2o=",
    "MINIO_SECRET_KEY": "generated-minio-secret",
}


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **{"ENVIRONMENT": "production", **_REAL, **overrides})


def test_production_starts_with_generated_secrets():
    assert _settings().environment == "production"


@pytest.mark.parametrize(
    ("name", "example"),
    [
        ("JWT_SECRET_KEY", "change-me-in-production"),
        ("ADMIN_SERVICE_CREDENTIAL", "admin-service-dev-credential-change-me-2026"),
        ("ADMIN_SERVICE_CREDENTIAL", "change-me-service-credential-in-production"),
        ("ADMIN_SERVICE_CREDENTIAL", "change-me-in-production"),
        ("TOKEN_ENCRYPTION_KEY", "V4zTm4hgeHbLOGT26eR2t2PMhig0fKjBZO-w0nz-w1o="),
        ("MINIO_SECRET_KEY", "change-me-minio-secret"),
    ],
)
def test_production_refuses_an_example_value_without_showing_it(name, example):
    with pytest.raises(ValidationError) as error:
        _settings(**{name: example})
    text = str(error.value)
    assert f"{name} must not use the example/default value" in text
    assert example not in text
    assert not any(value in text for value in _REAL.values())


@pytest.mark.parametrize("environment", ["development", "test", "staging"])
def test_other_environments_accept_the_code_defaults(environment, monkeypatch):
    for name in _REAL:
        monkeypatch.delenv(name, raising=False)
    assert Settings(_env_file=None, ENVIRONMENT=environment).environment == environment
