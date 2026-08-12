"""Usage & Limits Tracking, Phase 5: resource-count limit enforcement -
the local `COUNT(*)`-vs-effective-limit check every owning service
(instagram-service, automation-service) uses for `accounts`/`automations`/
`workflow_steps`/`message_templates`/`active_workflows`.
"""

import pytest

from sendlo_shared.exceptions import UsageLimitExceededException
from sendlo_shared.usage import enforce_resource_limit


def test_allows_when_under_limit():
    enforce_resource_limit(metric="automations", current_count=2, limit=5)  # no raise


def test_raises_at_exact_limit():
    with pytest.raises(UsageLimitExceededException) as exc_info:
        enforce_resource_limit(metric="automations", current_count=5, limit=5)

    assert exc_info.value.metric == "automations"
    assert exc_info.value.limit == 5
    assert exc_info.value.current == 5
    assert exc_info.value.errors[0]["message"] == "limit_exceeded"


def test_raises_when_over_limit():
    with pytest.raises(UsageLimitExceededException):
        enforce_resource_limit(metric="automations", current_count=10, limit=5)


def test_unlimited_sentinel_always_allows():
    enforce_resource_limit(metric="automations", current_count=1_000_000, limit=-1)  # no raise


def test_zero_limit_blocks_immediately():
    with pytest.raises(UsageLimitExceededException):
        enforce_resource_limit(metric="automations", current_count=0, limit=0)
