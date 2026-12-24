"""The `SEND_DM` step's `StepExecutor`. Routes through `DeliveryManager`
rather than `InstagramGraphClient` directly — eligibility, account lookup,
rate limiting, and Meta error handling are real, already-battle-tested
behavior worth not duplicating (see `DeliveryManager`'s module docstring).

Milestone M1.5: renders `step.config["message_template"]` via the shared
`TemplateRenderer`, using `VariableResolver`'s minimal
username/keyword/comment/link set — the same tokens the legacy path
supports, resolved from data captured on the execution/step at snapshot
time rather than any live lookup. Instagram-owned variables
(`creator_name`, `media_caption`) aren't resolvable yet; a template using
one renders with that token left literally in place (see
`TemplateRenderer`'s own docstring) until a media-aware step type adds them.

Transport (confirmed live, not just from docs): `execution.conversation_open`
picks Private Reply (before any real reply — comment-id keyed, valid up to
7 days, one-shot per comment) vs. the regular Send API (once a real
conversation has opened, e.g. after a WAIT_FOR_MESSAGE resume). This is a
capability decision keyed on conversation state, not on a step's position
in the workflow: a later SEND_DM before any reply still needs Private
Reply, and a future DM-triggered workflow's first SEND_DM would need the
Send API from the start.

Buttons (`step.config["buttons"]`, optional): a generic capability, not a
one-off "Follow" feature — each item is passed through to Meta verbatim,
shaped `{"type": "web_url"|"postback", "title": ..., "url"|"payload": ...}`.
Confirmed live on *both* transports: a real Button Template sent via
Private Reply rendered correctly and a real tap delivered a real
`messaging_postbacks` webhook. Meta documents at most 3 buttons per Button
Template — validated here, not in `InstagramGraphClient` (that's a thin
API-shape wrapper; this is where step authoring mistakes should surface).
"""

from app.core.free_tier import FREE_TIER_LIMITS
from app.services.delivery_manager import DeliveryManager
from app.services.exceptions import StepConfigError
from app.services.variable_resolver import VariableResolver
from app.services.workflow_context import WorkflowContext
from sendlo_shared.exceptions import UsageLimitExceededException
from sendlo_shared.redis import RedisClient
from sendlo_shared.templates import TemplateRenderer
from sendlo_shared.usage import check_and_consume, release, resolve_usage_period

MAX_BUTTONS = 3
ALLOWED_BUTTON_TYPES = {"web_url", "postback"}


def _validate_buttons(buttons: list[dict]) -> None:
    if len(buttons) > MAX_BUTTONS:
        raise StepConfigError(f"SEND_DM step config has {len(buttons)} buttons; Meta allows at most {MAX_BUTTONS}")
    for button in buttons:
        button_type = button.get("type")
        if button_type not in ALLOWED_BUTTON_TYPES:
            raise StepConfigError(f"SEND_DM step config has an unsupported button type: {button_type!r}")


class SendDMExecutor:
    def __init__(
        self,
        *,
        delivery_manager: DeliveryManager,
        renderer: TemplateRenderer | None = None,
        resolver: VariableResolver | None = None,
        redis_client: RedisClient | None = None,
    ) -> None:
        self._delivery_manager = delivery_manager
        self._renderer = renderer or TemplateRenderer()
        self._resolver = resolver or VariableResolver()
        self._redis = redis_client

    async def execute(self, context: WorkflowContext, step) -> None:
        template = step.config.get("message_template")
        if not template:
            raise StepConfigError("SEND_DM step config is missing 'message_template'")

        buttons = step.config.get("buttons")
        if buttons:
            _validate_buttons(buttons)

        execution = context.execution
        variables = self._resolver.resolve(execution, step)
        message = self._renderer.render(template, variables)

        # Usage & Limits Tracking, Phase 6: the monthly_dm/monthly_messages
        # flow limit - reserved atomically BEFORE the Meta call so a burst
        # of concurrent sends can never overshoot the plan's monthly quota
        # (see sendlo_shared.usage.gate's module docstring). `current` on
        # the raised exception isn't the live counter value - the gate's
        # Lua script only reports allowed/denied, not which of the paired
        # keys (monthly_dm vs the shared monthly_messages pool) was the
        # actual blocker - `limit` is what a client needs to show an
        # upgrade prompt. Redis unavailable fails OPEN, same policy as
        # every other plan-limit check in this service.
        period_id: str | None = None
        if self._redis is not None:
            user_id = str(execution.user_id)
            limits, period_id, period_end = await resolve_usage_period(
                self._redis, user_id, free_tier_default_limits=FREE_TIER_LIMITS
            )
            result = await check_and_consume(
                self._redis,
                user_id=user_id,
                metric_key="monthly_dm",
                limits=limits,
                period_id=period_id,
                period_end=period_end,
            )
            if not result.allowed:
                limit = limits.get("monthly_dm", 0)
                raise UsageLimitExceededException(
                    "Plan limit reached for monthly_dm", metric="monthly_dm", limit=limit, current=limit
                )

        try:
            if execution.conversation_open:
                await self._delivery_manager.send_message_now(
                    instagram_account_id=execution.instagram_account_id,
                    user_id=execution.user_id,
                    recipient_id=execution.recipient_id,
                    message=message,
                    buttons=buttons,
                )
            else:
                await self._delivery_manager.send_dm_now(
                    instagram_account_id=execution.instagram_account_id,
                    user_id=execution.user_id,
                    comment_id=execution.comment_id,
                    comment_created_at=execution.comment_created_at,
                    message=message,
                    buttons=buttons,
                )
        except Exception:
            # The Meta call itself failed - the reservation above must not
            # cost quota for a send that never actually happened (the
            # audit's "don't double-charge attempts/retries" finding).
            if self._redis is not None and period_id is not None:
                await release(self._redis, user_id=str(execution.user_id), metric_key="monthly_dm", period_id=period_id)
            raise
