"""`extract_and_validate_variables` — fail-fast on a typo'd/unknown
variable at save time (plan §11), mirroring automation-service's
`_extract_and_validate_variables` test coverage for the same primitive."""

import pytest

from app.core.variable_allowlist import extract_and_validate_variables
from sendlo_shared.exceptions import ValidationException


def test_allowed_variables_pass_through():
    tokens = extract_and_validate_variables(
        notification_key="workflow_failed", text="{{error_message}} in {{step_type}}, url {{dashboard_url}}"
    )
    assert tokens == ["error_message", "step_type", "dashboard_url"]


def test_unknown_variable_rejected():
    with pytest.raises(ValidationException) as exc_info:
        extract_and_validate_variables(notification_key="workflow_failed", text="Hi {{user_name}}")
    assert "user_name" in str(exc_info.value)


def test_unknown_notification_key_rejects_everything():
    with pytest.raises(ValidationException):
        extract_and_validate_variables(notification_key="not_a_real_key", text="{{anything}}")


def test_no_tokens_is_fine():
    assert extract_and_validate_variables(notification_key="workflow_failed", text="plain text, no tokens") == []


def test_duplicate_tokens_deduplicated_first_occurrence_order():
    tokens = extract_and_validate_variables(
        notification_key="workflow_failed", text="{{step_type}} {{error_message}} {{step_type}}"
    )
    assert tokens == ["step_type", "error_message"]
