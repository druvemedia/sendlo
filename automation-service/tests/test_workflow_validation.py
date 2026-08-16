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

import uuid

import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.services.workflow_validation import validate_workflow
from sendlo_shared.cache import EntitlementCacheEntry, entitlement_cache_key
from sendlo_shared.redis import RedisClient

_VALID_FOLLOW_GATE_CONFIG = {
    "confirm_message_template": "Click below to get access!",
    "prompt_message_template": "Please follow!",
    "retry_message_template": "Still not following.",
    "unavailable_message_template": "Can't verify right now.",
}


@pytest_asyncio.fixture
async def redis_client():
    client = RedisClient(get_settings().redis_url)
    yield client
    await client.close()


async def _seed_entitlement(redis_client, user_id, *, follow_gate: bool | None) -> None:
    """`follow_gate=None` seeds no cache entry at all (Free tier, no
    Subscription row - the real-world shape for scenario A)."""
    if follow_gate is None:
        return
    await redis_client.set_json(
        entitlement_cache_key(str(user_id)),
        EntitlementCacheEntry(
            subscription_active=True, features={"workflow": {"follow_gate": follow_gate}}
        ).model_dump(mode="json"),
    )


def test_follow_gate_missing_message_templates():
    errors = validate_step_configs([_step(0, "FOLLOW_GATE", {})])
    fields = {e["field"] for e in errors}
    assert fields == {
        "confirm_message_template", "prompt_message_template", "retry_message_template", "unavailable_message_template",
    }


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


def test_follow_gate_confirm_button_text_is_optional():
    """No `confirm_button_text` at all is valid - the default ("Confirm")
    is applied at send time, not required at publish time."""
    assert validate_step_configs([_step(0, "FOLLOW_GATE", _VALID_FOLLOW_GATE_CONFIG)]) == []


def test_follow_gate_custom_confirm_button_text_is_accepted():
    config = {**_VALID_FOLLOW_GATE_CONFIG, "confirm_button_text": "Get Access"}
    assert validate_step_configs([_step(0, "FOLLOW_GATE", config)]) == []


def test_follow_gate_blank_confirm_button_text_is_rejected():
    config = {**_VALID_FOLLOW_GATE_CONFIG, "confirm_button_text": "   "}
    errors = validate_step_configs([_step(0, "FOLLOW_GATE", config)])
    assert any(e["field"] == "confirm_button_text" for e in errors)


def test_follow_gate_confirm_button_text_too_long_is_rejected():
    config = {**_VALID_FOLLOW_GATE_CONFIG, "confirm_button_text": "x" * 21}
    errors = validate_step_configs([_step(0, "FOLLOW_GATE", config)])
    assert any(e["field"] == "confirm_button_text" and "20 characters" in e["message"] for e in errors)


# Scenario A: Free plan (no entitlement cache entry at all) cannot enable.
@pytest.mark.asyncio
async def test_publish_with_follow_gate_step_rejected_on_free_plan(redis_client):
    user_id = uuid.uuid4()
    await _seed_entitlement(redis_client, user_id, follow_gate=None)
    steps = [_step(0, "FOLLOW_GATE", _VALID_FOLLOW_GATE_CONFIG)]

    errors = await validate_workflow(steps, user_id=user_id, redis_client=redis_client)

    assert any(e["field"] == "follow_gate" and "isn't available" in e["message"] for e in errors)


# Scenario C: paid plan with the feature disabled by admin cannot enable.
@pytest.mark.asyncio
async def test_publish_with_follow_gate_step_rejected_when_plan_feature_is_false(redis_client):
    user_id = uuid.uuid4()
    await _seed_entitlement(redis_client, user_id, follow_gate=False)
    steps = [_step(0, "FOLLOW_GATE", _VALID_FOLLOW_GATE_CONFIG)]

    errors = await validate_workflow(steps, user_id=user_id, redis_client=redis_client)

    assert any(e["field"] == "follow_gate" and "isn't available" in e["message"] for e in errors)


# Scenario B: paid plan with the feature enabled can enable.
@pytest.mark.asyncio
async def test_publish_with_follow_gate_step_accepted_when_plan_feature_is_true(redis_client):
    user_id = uuid.uuid4()
    await _seed_entitlement(redis_client, user_id, follow_gate=True)
    steps = [_step(0, "FOLLOW_GATE", _VALID_FOLLOW_GATE_CONFIG)]

    errors = await validate_workflow(steps, user_id=user_id, redis_client=redis_client)

    assert errors == []


@pytest.mark.asyncio
async def test_publish_without_any_follow_gate_step_is_unaffected_by_entitlement(redis_client):
    user_id = uuid.uuid4()
    await _seed_entitlement(redis_client, user_id, follow_gate=None)
    steps = [_step(0, "SEND_DM", {"message_template": "hi"})]

    errors = await validate_workflow(steps, user_id=user_id, redis_client=redis_client)

    assert errors == []


@pytest.mark.asyncio
async def test_shape_errors_still_reported_even_while_unentitled(redis_client):
    """A creator authoring a follow-gate step while unentitled still sees
    complete, useful validation for the step's own config, not just the
    one blocking "not available" message."""
    user_id = uuid.uuid4()
    await _seed_entitlement(redis_client, user_id, follow_gate=False)
    steps = [_step(0, "FOLLOW_GATE", {})]

    errors = await validate_workflow(steps, user_id=user_id, redis_client=redis_client)

    fields = {e["field"] for e in errors}
    assert "follow_gate" in fields
    assert "prompt_message_template" in fields


# Reported production bug: a plan's `features` had `follow_gate: true`
# nested under `instagram` (never read by any consumer) instead of under
# `workflow` (the actual entitlement path this check reads) - the missing
# `workflow.follow_gate` correctly still blocks publish; this pins that the
# stray `instagram.follow_gate` key has no effect, confirming it's not a
# legacy/alternate path this check ever needs to fall back to.
@pytest.mark.asyncio
async def test_publish_rejected_when_only_instagram_follow_gate_is_set_without_workflow_follow_gate(redis_client):
    user_id = uuid.uuid4()
    await redis_client.set_json(
        entitlement_cache_key(str(user_id)),
        EntitlementCacheEntry(
            subscription_active=True,
            features={
                "instagram": {
                    "enabled": True, "follow_gate": True, "hide_comment": True, "public_reply": True,
                    "require_follow": True, "follow_verification": True, "interactive_buttons": True,
                },
                "workflow": {"builder": True, "wait_step": True, "media_specific_automation": True},
            },
        ).model_dump(mode="json"),
    )
    steps = [_step(0, "FOLLOW_GATE", _VALID_FOLLOW_GATE_CONFIG)]

    errors = await validate_workflow(steps, user_id=user_id, redis_client=redis_client)

    assert any(e["field"] == "follow_gate" and "isn't available" in e["message"] for e in errors)


# Scenario G: a direct API-level publish call while unentitled is rejected -
# same mechanism as the tests above, this just spells out the "API bypass"
# framing explicitly.
@pytest.mark.asyncio
async def test_direct_publish_call_is_rejected_when_unentitled_even_with_valid_step_config(redis_client):
    user_id = uuid.uuid4()
    await _seed_entitlement(redis_client, user_id, follow_gate=False)
    steps = [_step(0, "FOLLOW_GATE", _VALID_FOLLOW_GATE_CONFIG)]

    errors = await validate_workflow(steps, user_id=user_id, redis_client=redis_client)

    assert errors == [{"step": None, "field": "follow_gate", "message": "The follow-gate feature isn't available on your current plan."}]
