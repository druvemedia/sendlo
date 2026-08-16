"""Publish-time validation for workflow step configs.

Catches creator mistakes when a workflow is *saved*, not the first time a
real fan triggers it — mirrors the runtime checks already in
`SendDMExecutor`/etc. (instagram-service), just surfaced far earlier.
Deliberately covers config *shape* only (button count/types, required
fields) — instagram-service's executors remain the runtime source of truth
and are not being duplicated here beyond what a creator can actually fix
before publishing.

Deliberately does NOT reject unknown `{{template}}` variables —
`TemplateRenderer` leaves unrecognized tokens untouched by design (so a
future Instagram-owned variable like `creator_name` degrades gracefully
instead of breaking existing templates); enforcing "known variables only"
here would contradict that already-made decision.

Two numeric limits below are carried over from values confirmed live
against Meta's docs *for a different, adjacent feature* (Quick Replies'
20-character title limit) or from general knowledge (Instagram's ~2200
character comment limit) — neither has been independently re-verified here
against Button Template / public-reply-specific documentation. Flagged
inline; treat as a reasonable default, not a guaranteed Meta figure.
"""

import uuid

from app.core.free_tier import FREE_TIER_FEATURES
from sendlo_shared.entitlement import get_effective_features
from sendlo_shared.enums import InteractionType, StepType
from sendlo_shared.redis import RedisClient

MAX_BUTTONS = 3
ALLOWED_BUTTON_TYPES = {"web_url", "postback"}
# Confirmed live for Quick Replies specifically ("titles up to 20
# characters"); applied here to Button/Generic Template titles too since
# neither of those pages documented a different limit — not independently
# re-verified for this exact case.
MAX_BUTTON_TITLE_LENGTH = 20
# Instagram's general ~2200 character comment/caption limit — not
# specifically re-verified against Public Reply's own documentation.
MAX_PUBLIC_REPLY_LENGTH = 2200


def _error(step_order: int, field: str, message: str) -> dict:
    return {"step": step_order, "field": field, "message": message}


def _validate_buttons(step_order: int, buttons: list) -> list[dict]:
    errors: list[dict] = []

    if len(buttons) > MAX_BUTTONS:
        errors.append(_error(step_order, "buttons", f"Maximum {MAX_BUTTONS} buttons allowed"))

    titles = [button.get("title") for button in buttons]
    if len(titles) != len(set(titles)):
        errors.append(_error(step_order, "buttons", "Button titles must be unique"))

    postback_payloads = [button.get("payload") for button in buttons if button.get("type") == "postback"]
    if len(postback_payloads) != len(set(postback_payloads)):
        errors.append(_error(step_order, "buttons", "Postback payloads must be unique"))

    for button in buttons:
        button_type = button.get("type")
        if button_type not in ALLOWED_BUTTON_TYPES:
            errors.append(_error(step_order, "buttons", f"Unsupported button type: {button_type!r}"))
            continue

        title = button.get("title") or ""
        if not title:
            errors.append(_error(step_order, "buttons", "Every button requires a title"))
        elif len(title) > MAX_BUTTON_TITLE_LENGTH:
            errors.append(
                _error(step_order, "buttons", f"Button title must be at most {MAX_BUTTON_TITLE_LENGTH} characters")
            )

        if button_type == "web_url" and not (button.get("url") or "").startswith("https://"):
            errors.append(_error(step_order, "buttons", "web_url buttons require an https:// URL"))
        if button_type == "postback" and not button.get("payload"):
            errors.append(_error(step_order, "buttons", "postback buttons require a payload"))

    return errors


def _validate_send_dm(step_order: int, config: dict) -> list[dict]:
    errors: list[dict] = []
    # A `template_id` that hasn't resolved yet (see `workflow_template_
    # resolver.resolve_step_templates`, which runs before this) still
    # satisfies "a message source was provided" — its own resolution
    # failure (not found, unsupported variable) is reported separately so
    # this doesn't also emit a redundant "message_template is required".
    if not config.get("message_template") and not config.get("template_id"):
        errors.append(_error(step_order, "message_template", "message_template or template_id is required"))

    buttons = config.get("buttons")
    if buttons:
        errors.extend(_validate_buttons(step_order, buttons))

    return errors


def _validate_public_reply(step_order: int, config: dict) -> list[dict]:
    errors: list[dict] = []
    template = config.get("message_template")
    if not template and not config.get("template_id"):
        errors.append(_error(step_order, "message_template", "message_template or template_id is required"))
    elif template and len(template) > MAX_PUBLIC_REPLY_LENGTH:
        errors.append(
            _error(step_order, "message_template", f"Must be at most {MAX_PUBLIC_REPLY_LENGTH} characters")
        )
    return errors


MIN_FOLLOW_GATE_RETRIES = 1
MAX_FOLLOW_GATE_RETRIES = 10


def _validate_follow_gate(step_order: int, config: dict) -> list[dict]:
    """Shape-only, same posture as every other validator here — instagram-
    service's `WorkflowEngine`/`FollowGatePrompter` remain the runtime
    source of truth (see this module's own docstring). Whether the feature
    is *allowed to be published at all* is a separate, workflow-level
    check — see `_validate_follow_gate_availability`.

    `confirm_message_template` (required, same as the other three): the
    initial "click to confirm" access message a FOLLOW_GATE step now sends
    first, before ever checking follow status — see
    `WorkflowEngine._start_follow_gate`'s docstring for the full two-phase
    flow this enables (a creator no longer chains a separate SEND_DM step
    before FOLLOW_GATE to get an initial message, which was the exact
    cause of the reported "two messages sent back-to-back" bug: that
    SEND_DM step completed unconditionally with no real pause before it).

    `confirm_button_text` (optional, defaults to "Confirm" at send time —
    see `FollowGatePrompter.send_confirm`): the message body
    (`confirm_message_template`) and the button label are deliberately
    separate fields, not one encoded inside the other — same reasoning
    `_validate_buttons` already applies to every SEND_DM button title,
    reused here (non-empty after stripping surrounding whitespace, at most
    `MAX_BUTTON_TITLE_LENGTH` characters). Never used to identify the
    Confirm action at runtime — only the fixed `FOLLOW_GATE_CONFIRM_PAYLOAD`
    postback and "which step is WAITING" do that (see
    `WorkflowEngine.resume_follow_gate`'s docstring) — so relabelling this
    button can never break interaction handling.
    """
    errors: list[dict] = []
    for field in (
        "confirm_message_template", "prompt_message_template", "retry_message_template", "unavailable_message_template",
    ):
        if not config.get(field):
            errors.append(_error(step_order, field, f"{field} is required"))

    confirm_button_text = config.get("confirm_button_text")
    if confirm_button_text is not None:
        stripped = confirm_button_text.strip()
        if not stripped:
            errors.append(_error(step_order, "confirm_button_text", "confirm_button_text must not be blank"))
        elif len(stripped) > MAX_BUTTON_TITLE_LENGTH:
            errors.append(
                _error(
                    step_order, "confirm_button_text",
                    f"confirm_button_text must be at most {MAX_BUTTON_TITLE_LENGTH} characters",
                )
            )

    max_retries = config.get("max_retries")
    if max_retries is not None and not (MIN_FOLLOW_GATE_RETRIES <= max_retries <= MAX_FOLLOW_GATE_RETRIES):
        errors.append(
            _error(
                step_order, "max_retries",
                f"max_retries must be between {MIN_FOLLOW_GATE_RETRIES} and {MAX_FOLLOW_GATE_RETRIES}",
            )
        )

    timeout_hours = config.get("timeout_hours")
    if timeout_hours is not None and timeout_hours <= 0:
        errors.append(_error(step_order, "timeout_hours", "timeout_hours must be greater than 0"))

    return errors


async def _validate_follow_gate_availability(
    steps: list[dict], *, user_id: uuid.UUID, redis_client: RedisClient
) -> list[dict]:
    """A workflow-level (not per-step) gate: publishing any FOLLOW_GATE
    step at all is refused unless the creator's current plan entitles them
    to it (Follow Gate / Phase 2 — a plan-level entitlement, admin-
    configurable via `Plan.features["workflow"]["follow_gate"]`, propagated
    through the existing entitlement cache; no longer an env-var flag).
    Independent of `_validate_follow_gate`'s shape checks above, so a
    creator authoring a follow-gate step while unentitled still sees
    complete, useful validation errors for the step's own config, not just
    this one blocking message.
    """
    if not any(step["step_type"] == StepType.FOLLOW_GATE for step in steps):
        return []
    features = await get_effective_features(redis_client, str(user_id), free_tier_default=FREE_TIER_FEATURES)
    if features.get("workflow", {}).get("follow_gate", False):
        return []
    return [
        _error(
            None, "follow_gate",
            "The follow-gate feature isn't available on your current plan.",
        )
    ]


def _validate_wait_for_message(step_order: int, config: dict) -> list[dict]:
    errors: list[dict] = []

    interaction_types = config.get("interaction_types")
    if interaction_types is not None:
        if not interaction_types:
            errors.append(_error(step_order, "interaction_types", "interaction_types must not be empty"))
        else:
            valid_values = {member.value for member in InteractionType}
            invalid = [value for value in interaction_types if value not in valid_values]
            if invalid:
                errors.append(
                    _error(step_order, "interaction_types", f"Invalid interaction type(s): {invalid}")
                )

    timeout_hours = config.get("timeout_hours")
    if timeout_hours is not None and timeout_hours <= 0:
        errors.append(_error(step_order, "timeout_hours", "timeout_hours must be greater than 0"))

    return errors


# HIDE_COMMENT deliberately has no entry — empty config is valid and there
# is nothing else to check (see HideCommentExecutor's own tests).
_VALIDATORS_BY_STEP_TYPE = {
    StepType.SEND_DM: _validate_send_dm,
    StepType.PUBLIC_REPLY: _validate_public_reply,
    StepType.WAIT_FOR_MESSAGE: _validate_wait_for_message,
    StepType.FOLLOW_GATE: _validate_follow_gate,
}


def validate_step_configs(steps: list[dict]) -> list[dict]:
    """Returns every config error found across all steps (not fail-fast on
    the first) so a creator sees every problem in one publish attempt."""
    errors: list[dict] = []
    for step in steps:
        validator = _VALIDATORS_BY_STEP_TYPE.get(step["step_type"])
        if validator is not None:
            errors.extend(validator(step["step_order"], step.get("config") or {}))
    return errors


def validate_basic_shape(steps: list[dict]) -> list[dict]:
    """Structural checks that have to hold before per-step-type config
    validation is even meaningful (a duplicate step_order makes "step 2's
    config" ambiguous)."""
    if not steps:
        return [{"step": None, "field": "steps", "message": "A workflow must have at least one step"}]

    orders = [step["step_order"] for step in steps]
    if len(orders) != len(set(orders)):
        return [{"step": None, "field": "steps", "message": "Step orders must be unique within a workflow"}]

    return []


async def validate_workflow(steps: list[dict], *, user_id: uuid.UUID, redis_client: RedisClient) -> list[dict]:
    """The full publish-time check: structural shape, then (only if the
    shape itself is sound) per-step-type config validation. Used both by
    `WorkflowService.publish_workflow` (raises on any error) and the
    `/automation/workflow/analyze` endpoint (reports errors without
    raising, alongside lint warnings). Async solely because of the
    entitlement check below (a real Redis read) — every other validator
    in this module stays plain sync shape-checking.
    """
    shape_errors = validate_basic_shape(steps)
    if shape_errors:
        return shape_errors
    availability_errors = await _validate_follow_gate_availability(steps, user_id=user_id, redis_client=redis_client)
    return validate_step_configs(steps) + availability_errors
