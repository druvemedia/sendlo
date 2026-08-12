"""Unit tests for `validate_step_configs` — pure function, no DB/HTTP."""

from app.services.workflow_validation import validate_step_configs


def _step(step_order: int, step_type: str, config: dict | None = None) -> dict:
    return {"step_order": step_order, "step_type": step_type, "config": config or {}}


def test_valid_steps_produce_no_errors():
    steps = [
        _step(0, "SEND_DM", {"message_template": "hi"}),
        _step(1, "PUBLIC_REPLY", {"message_template": "thanks!"}),
        _step(2, "HIDE_COMMENT", {}),
        _step(3, "WAIT_FOR_MESSAGE", {"timeout_hours": 24, "interaction_types": ["MESSAGE", "POSTBACK"]}),
    ]

    assert validate_step_configs(steps) == []


def test_hide_comment_empty_config_is_always_valid():
    assert validate_step_configs([_step(0, "HIDE_COMMENT", {})]) == []


# ----------------------------------------------------------------------
# SEND_DM
# ----------------------------------------------------------------------


def test_send_dm_missing_message_template():
    errors = validate_step_configs([_step(0, "SEND_DM", {})])
    assert errors == [
        {"step": 0, "field": "message_template", "message": "message_template or template_id is required"}
    ]


def test_send_dm_template_id_alone_satisfies_shape_check():
    """`template_id` is resolved into `message_template` upstream (see
    `workflow_template_resolver`) before this runs — this only checks that
    *a* message source was provided, not which one."""
    errors = validate_step_configs([_step(0, "SEND_DM", {"template_id": "11111111-1111-1111-1111-111111111111"})])
    assert errors == []


def test_send_dm_too_many_buttons():
    buttons = [{"type": "postback", "title": f"Opt {i}", "payload": f"opt_{i}"} for i in range(4)]
    errors = validate_step_configs([_step(0, "SEND_DM", {"message_template": "pick", "buttons": buttons})])
    assert any("Maximum 3 buttons" in e["message"] for e in errors)


def test_send_dm_duplicate_button_titles():
    buttons = [
        {"type": "postback", "title": "Same", "payload": "a"},
        {"type": "postback", "title": "Same", "payload": "b"},
    ]
    errors = validate_step_configs([_step(0, "SEND_DM", {"message_template": "hi", "buttons": buttons})])
    assert any("unique" in e["message"] and "title" in e["message"] for e in errors)


def test_send_dm_duplicate_postback_payloads():
    buttons = [
        {"type": "postback", "title": "A", "payload": "same"},
        {"type": "postback", "title": "B", "payload": "same"},
    ]
    errors = validate_step_configs([_step(0, "SEND_DM", {"message_template": "hi", "buttons": buttons})])
    assert any("Postback payloads" in e["message"] for e in errors)


def test_send_dm_unsupported_button_type():
    buttons = [{"type": "phone_number", "title": "Call", "payload": "+1555"}]
    errors = validate_step_configs([_step(0, "SEND_DM", {"message_template": "hi", "buttons": buttons})])
    assert any("Unsupported button type" in e["message"] for e in errors)


def test_send_dm_web_url_button_requires_https():
    buttons = [{"type": "web_url", "title": "Visit", "url": "http://insecure.example.com"}]
    errors = validate_step_configs([_step(0, "SEND_DM", {"message_template": "hi", "buttons": buttons})])
    assert any("https://" in e["message"] for e in errors)


def test_send_dm_postback_button_requires_payload():
    buttons = [{"type": "postback", "title": "Go"}]
    errors = validate_step_configs([_step(0, "SEND_DM", {"message_template": "hi", "buttons": buttons})])
    assert any("payload" in e["message"] for e in errors)


def test_send_dm_button_title_too_long():
    buttons = [{"type": "postback", "title": "x" * 21, "payload": "p"}]
    errors = validate_step_configs([_step(0, "SEND_DM", {"message_template": "hi", "buttons": buttons})])
    assert any("at most 20 characters" in e["message"] for e in errors)


def test_send_dm_button_missing_title():
    buttons = [{"type": "postback", "payload": "p"}]
    errors = validate_step_configs([_step(0, "SEND_DM", {"message_template": "hi", "buttons": buttons})])
    assert any("requires a title" in e["message"] for e in errors)


def test_send_dm_unknown_template_variables_are_not_an_error():
    """TemplateRenderer deliberately leaves unrecognized {{tokens}} in
    place rather than erroring — publish-time validation must not
    contradict that by rejecting them.
    """
    errors = validate_step_configs(
        [_step(0, "SEND_DM", {"message_template": "Hi {{creator_name}}, welcome!"})]
    )
    assert errors == []


# ----------------------------------------------------------------------
# PUBLIC_REPLY
# ----------------------------------------------------------------------


def test_public_reply_missing_message_template():
    errors = validate_step_configs([_step(0, "PUBLIC_REPLY", {})])
    assert errors == [
        {"step": 0, "field": "message_template", "message": "message_template or template_id is required"}
    ]


def test_public_reply_template_id_alone_satisfies_shape_check():
    errors = validate_step_configs(
        [_step(0, "PUBLIC_REPLY", {"template_id": "11111111-1111-1111-1111-111111111111"})]
    )
    assert errors == []


def test_public_reply_too_long():
    errors = validate_step_configs([_step(0, "PUBLIC_REPLY", {"message_template": "x" * 2201})])
    assert any("at most 2200 characters" in e["message"] for e in errors)


# ----------------------------------------------------------------------
# WAIT_FOR_MESSAGE
# ----------------------------------------------------------------------


def test_wait_for_message_empty_interaction_types():
    errors = validate_step_configs([_step(0, "WAIT_FOR_MESSAGE", {"interaction_types": []})])
    assert any("must not be empty" in e["message"] for e in errors)


def test_wait_for_message_invalid_interaction_type():
    errors = validate_step_configs([_step(0, "WAIT_FOR_MESSAGE", {"interaction_types": ["MESSAGE", "STORY_REPLY"]})])
    assert any("Invalid interaction type" in e["message"] for e in errors)


def test_wait_for_message_no_interaction_types_key_is_valid():
    """Absent `interaction_types` (today's existing default behavior,
    MESSAGE-only) must not be flagged as an error."""
    assert validate_step_configs([_step(0, "WAIT_FOR_MESSAGE", {})]) == []


def test_wait_for_message_zero_timeout():
    errors = validate_step_configs([_step(0, "WAIT_FOR_MESSAGE", {"timeout_hours": 0})])
    assert any("greater than 0" in e["message"] for e in errors)


def test_wait_for_message_negative_timeout():
    errors = validate_step_configs([_step(0, "WAIT_FOR_MESSAGE", {"timeout_hours": -1})])
    assert any("greater than 0" in e["message"] for e in errors)


# ----------------------------------------------------------------------
# Multiple errors across multiple steps
# ----------------------------------------------------------------------


def test_collects_errors_across_all_steps_not_fail_fast():
    steps = [
        _step(0, "SEND_DM", {}),
        _step(1, "PUBLIC_REPLY", {}),
    ]
    errors = validate_step_configs(steps)
    assert {e["step"] for e in errors} == {0, 1}


# ----------------------------------------------------------------------
# FOLLOW_GATE (Follow to Get Link)
# ----------------------------------------------------------------------

import app.services.workflow_validation as workflow_validation_module
from app.core.config import Settings
from app.services.workflow_validation import validate_workflow

_VALID_FOLLOW_GATE_CONFIG = {
    "prompt_message_template": "Please follow!",
    "retry_message_template": "Still not following.",
    "unavailable_message_template": "Can't verify right now.",
}


def _with_flag(monkeypatch, *, enabled: bool) -> None:
    monkeypatch.setattr(
        workflow_validation_module, "get_settings", lambda: Settings(INSTAGRAM_FOLLOW_GATE=enabled)
    )


def test_follow_gate_missing_message_templates():
    errors = validate_step_configs([_step(0, "FOLLOW_GATE", {})])
    fields = {e["field"] for e in errors}
    assert fields == {"prompt_message_template", "retry_message_template", "unavailable_message_template"}


def test_follow_gate_valid_config_produces_no_shape_errors():
    assert validate_step_configs([_step(0, "FOLLOW_GATE", _VALID_FOLLOW_GATE_CONFIG)]) == []


def test_follow_gate_max_retries_out_of_range():
    errors = validate_step_configs(
        [_step(0, "FOLLOW_GATE", {**_VALID_FOLLOW_GATE_CONFIG, "max_retries": 0})]
    )
    assert any("max_retries" in e["field"] for e in errors)

    errors = validate_step_configs(
        [_step(0, "FOLLOW_GATE", {**_VALID_FOLLOW_GATE_CONFIG, "max_retries": 11})]
    )
    assert any("max_retries" in e["field"] for e in errors)


def test_follow_gate_zero_timeout():
    errors = validate_step_configs(
        [_step(0, "FOLLOW_GATE", {**_VALID_FOLLOW_GATE_CONFIG, "timeout_hours": 0})]
    )
    assert any("greater than 0" in e["message"] for e in errors)


def test_publish_with_follow_gate_step_rejected_while_feature_flag_off(monkeypatch):
    _with_flag(monkeypatch, enabled=False)
    steps = [_step(0, "FOLLOW_GATE", _VALID_FOLLOW_GATE_CONFIG)]

    errors = validate_workflow(steps)

    assert any(e["field"] == "follow_gate" and "isn't enabled" in e["message"] for e in errors)


def test_publish_with_follow_gate_step_accepted_while_feature_flag_on(monkeypatch):
    _with_flag(monkeypatch, enabled=True)
    steps = [_step(0, "FOLLOW_GATE", _VALID_FOLLOW_GATE_CONFIG)]

    errors = validate_workflow(steps)

    assert errors == []


def test_publish_without_any_follow_gate_step_is_unaffected_by_the_flag(monkeypatch):
    _with_flag(monkeypatch, enabled=False)
    steps = [_step(0, "SEND_DM", {"message_template": "hi"})]

    errors = validate_workflow(steps)

    assert errors == []


def test_shape_errors_still_reported_even_while_feature_flag_is_off(monkeypatch):
    """A creator authoring a follow-gate step while the feature is off
    still sees complete, useful validation for the step's own config, not
    just the one blocking "not enabled" message."""
    _with_flag(monkeypatch, enabled=False)
    steps = [_step(0, "FOLLOW_GATE", {})]

    errors = validate_workflow(steps)

    fields = {e["field"] for e in errors}
    assert "follow_gate" in fields
    assert "prompt_message_template" in fields
