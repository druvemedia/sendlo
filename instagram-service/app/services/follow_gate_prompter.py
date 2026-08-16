"""Sends the four messages a `FOLLOW_GATE` step can send (Follow to Get
Link) — the initial "click to confirm" access message (one Confirm
button), the "please follow" prompt (once confirmed and not yet following),
the "still not following, try again" retry, and the "can't verify right
now" message — and builds the fixed two-button pair (Visit Profile / I'm
Following) every prompt/retry send carries.

Mirrors `SendDMExecutor`'s established patterns exactly rather than
inventing new ones: the same `monthly_dm`/`monthly_messages` quota gate
(these are real DM sends, same as any other SEND_DM step, so they cost
quota the same way), the same `execution.conversation_open` transport
switch (Private Reply vs. Send API), the same `TemplateRenderer`/
`VariableResolver` combination. The one addition is a `creator_username`
template variable (the CONNECTED account's own username, for "follow
@creator_username" copy) — not part of `VariableResolver`'s
`WORKFLOW_SUPPORTED_VARIABLES` (that set is the *commenter*-side vocabulary
username/keyword/comment/link); `TemplateRenderer` leaves any token it
isn't given untouched by design, so adding this one is additive and safe
for every other step type's templates.
"""

import uuid

from app.core.free_tier import FREE_TIER_LIMITS
from app.models.workflow_execution import WorkflowExecution
from app.models.workflow_execution_step import WorkflowExecutionStep
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.services.delivery_manager import DeliveryManager
from app.services.variable_resolver import VariableResolver
from sendlo_shared.exceptions import UsageLimitExceededException
from sendlo_shared.redis import RedisClient
from sendlo_shared.templates import TemplateRenderer
from sendlo_shared.usage import check_and_consume, release, resolve_usage_period

# Not a security boundary (see WorkflowEngine.resume_follow_gate's module
# docstring — "which step type is WAITING" is what authorizes a check, not
# this payload string) - just a stable, human-readable value for the
# `resolved_by` audit snapshot and Meta's own webhook payload.
FOLLOW_GATE_VERIFY_PAYLOAD = "follow_gate_verify"

# Same "not a security boundary" reasoning as FOLLOW_GATE_VERIFY_PAYLOAD -
# any postback while the step is WAITING triggers a real follow check
# (see WorkflowEngine.resume_follow_gate); this payload is never compared
# against, only recorded.
FOLLOW_GATE_CONFIRM_PAYLOAD = "follow_gate_confirm"

DEFAULT_VISIT_PROFILE_BUTTON_TEXT = "Visit Profile"
DEFAULT_IM_FOLLOWING_BUTTON_TEXT = "I'm Following"
DEFAULT_CONFIRM_BUTTON_TEXT = "Confirm"


class FollowGatePrompter:
    def __init__(
        self,
        *,
        delivery_manager: DeliveryManager,
        account_repo: InstagramAccountRepository,
        renderer: TemplateRenderer | None = None,
        resolver: VariableResolver | None = None,
        redis_client: RedisClient | None = None,
    ) -> None:
        self._delivery_manager = delivery_manager
        self._accounts = account_repo
        self._renderer = renderer or TemplateRenderer()
        self._resolver = resolver or VariableResolver()
        self._redis = redis_client

    async def _build_buttons(self, instagram_account_id: uuid.UUID) -> list[dict]:
        account = await self._accounts.get_by_id(instagram_account_id)
        buttons = []
        # Nullable — never guaranteed populated (see InstagramAccount's own
        # docstring: best-effort, refreshed on its own cadence). A missing
        # username just means no Visit Profile button, not a failure.
        if account is not None and account.username:
            buttons.append(
                {
                    "type": "web_url",
                    "title": DEFAULT_VISIT_PROFILE_BUTTON_TEXT,
                    "url": f"https://instagram.com/{account.username}",
                }
            )
        buttons.append(
            {"type": "postback", "title": DEFAULT_IM_FOLLOWING_BUTTON_TEXT, "payload": FOLLOW_GATE_VERIFY_PAYLOAD}
        )
        return buttons

    async def _render(self, execution: WorkflowExecution, step: WorkflowExecutionStep, template: str) -> str:
        account = await self._accounts.get_by_id(execution.instagram_account_id)
        variables = {
            **self._resolver.resolve(execution, step),
            "creator_username": account.username if account is not None else None,
        }
        return self._renderer.render(template, variables)

    async def _send(
        self, execution: WorkflowExecution, *, message: str, buttons: list[dict] | None
    ) -> None:
        """Reserves `monthly_dm`/`monthly_messages` quota before sending,
        released on a Meta send failure — identical policy to
        `SendDMExecutor.execute`, since this is the same kind of DM send.
        """
        period_id: str | None = None
        if self._redis is not None:
            user_id = str(execution.user_id)
            limits, period_id, period_end = await resolve_usage_period(
                self._redis, user_id, free_tier_default_limits=FREE_TIER_LIMITS
            )
            result = await check_and_consume(
                self._redis, user_id=user_id, metric_key="monthly_dm", limits=limits,
                period_id=period_id, period_end=period_end,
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
            if self._redis is not None and period_id is not None:
                await release(self._redis, user_id=str(execution.user_id), metric_key="monthly_dm", period_id=period_id)
            raise

    async def send_confirm(self, execution: WorkflowExecution, step: WorkflowExecutionStep) -> None:
        """The initial access/access-confirmation message — creator-
        configured (`confirm_message_template`), one Confirm button. Sent
        the moment a FOLLOW_GATE step is reached; the actual "please
        follow" prompt is only sent later, from `resume_follow_gate`,
        and only if the Confirm tap's own live follow-check comes back
        NOT_FOLLOWING (see that method's docstring for the full flow).

        Button *label* (`confirm_button_text`, creator-configurable,
        defaults to "Confirm") and button *identity* (`payload`, always
        the fixed `FOLLOW_GATE_CONFIRM_PAYLOAD`) are deliberately separate
        concepts — `workflow_interaction_consumer` never inspects the
        label to decide what a tap means (see `WorkflowEngine.
        resume_follow_gate`'s module docstring: "which step type is
        WAITING" is what authorizes/routes a check, not any button text or
        payload string), so relabelling this button can never change what
        tapping it does.
        """
        message = await self._render(execution, step, step.config["confirm_message_template"])
        button_text = step.config.get("confirm_button_text") or DEFAULT_CONFIRM_BUTTON_TEXT
        buttons = [{"type": "postback", "title": button_text, "payload": FOLLOW_GATE_CONFIRM_PAYLOAD}]
        await self._send(execution, message=message, buttons=buttons)

    async def send_prompt(self, execution: WorkflowExecution, step: WorkflowExecutionStep) -> None:
        message = await self._render(execution, step, step.config["prompt_message_template"])
        buttons = await self._build_buttons(execution.instagram_account_id)
        await self._send(execution, message=message, buttons=buttons)

    async def send_retry(self, execution: WorkflowExecution, step: WorkflowExecutionStep) -> None:
        message = await self._render(execution, step, step.config["retry_message_template"])
        buttons = await self._build_buttons(execution.instagram_account_id)
        await self._send(execution, message=message, buttons=buttons)

    async def send_unavailable(self, execution: WorkflowExecution, step: WorkflowExecutionStep) -> None:
        message = await self._render(execution, step, step.config["unavailable_message_template"])
        await self._send(execution, message=message, buttons=None)
