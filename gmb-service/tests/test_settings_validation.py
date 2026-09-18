"""AI-COMMON-6: minimal, deterministic validation on the AI-COMMON-5
cross-service settings — `REVIEW_SERVICE_URL`'s scheme (SSRF-adjacent
hardening: catches an operator misconfiguration at startup, not a
hostile-caller defense, since nothing request-derived ever reaches this
value) and the bounded timeout/cooldown fields. Pure `Settings`
construction, no DB, no network.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.config import Settings


def _settings(**overrides) -> dict:
    """`Settings()` reads real env/`.env` — `model_construct` would skip
    validators entirely, so this goes through `.model_validate` against
    the current environment's values with explicit overrides, exercising
    the real validators exactly as a fresh process boot would."""
    from app.core.config import get_settings

    base = get_settings().model_dump(by_alias=False)
    base.update(overrides)
    return base


class TestReviewServiceUrlValidation:
    def test_accepts_docker_service_dns_name(self):
        s = Settings(**_settings(review_service_url="http://review-service:8000"))
        assert s.review_service_url == "http://review-service:8000"

    def test_accepts_localhost(self):
        s = Settings(**_settings(review_service_url="http://localhost:8000"))
        assert s.review_service_url == "http://localhost:8000"

    def test_accepts_https(self):
        s = Settings(**_settings(review_service_url="https://review-service:8443"))
        assert s.review_service_url == "https://review-service:8443"

    def test_strips_whitespace(self):
        s = Settings(**_settings(review_service_url="  http://review-service:8000  "))
        assert s.review_service_url == "http://review-service:8000"

    @pytest.mark.parametrize(
        "bad_url",
        [
            "review-service:8000",  # no scheme at all
            "ftp://review-service:8000",  # wrong scheme
            "file:///etc/passwd",  # wrong scheme, classic SSRF-adjacent target
            "javascript:alert(1)",  # wrong scheme
            "",  # empty
            "   ",  # whitespace only
            "http://",  # scheme with no host
        ],
    )
    def test_rejects_invalid_url(self, bad_url):
        with pytest.raises(ValidationError):
            Settings(**_settings(review_service_url=bad_url))


class TestReviewServiceCallTimeoutValidation:
    def test_accepts_the_default(self):
        s = Settings(**_settings(review_service_call_timeout_seconds=10.0))
        assert s.review_service_call_timeout_seconds == 10.0

    def test_accepts_the_upper_bound(self):
        s = Settings(**_settings(review_service_call_timeout_seconds=60.0))
        assert s.review_service_call_timeout_seconds == 60.0

    @pytest.mark.parametrize("bad_value", [0.0, -1.0, -100.0])
    def test_rejects_non_positive(self, bad_value):
        with pytest.raises(ValidationError):
            Settings(**_settings(review_service_call_timeout_seconds=bad_value))

    def test_rejects_above_the_bound(self):
        with pytest.raises(ValidationError):
            Settings(**_settings(review_service_call_timeout_seconds=61.0))


class TestReviewServiceConfigRefreshFailureCooldownValidation:
    def test_accepts_the_default(self):
        s = Settings(**_settings(review_service_config_refresh_failure_cooldown_seconds=5.0))
        assert s.review_service_config_refresh_failure_cooldown_seconds == 5.0

    @pytest.mark.parametrize("bad_value", [0.0, -1.0])
    def test_rejects_non_positive(self, bad_value):
        with pytest.raises(ValidationError):
            Settings(**_settings(review_service_config_refresh_failure_cooldown_seconds=bad_value))
