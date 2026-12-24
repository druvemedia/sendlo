"""The `PUBLIC_REPLY` step's `StepExecutor` — posts a public reply to the
triggering comment (`InstagramGraphClient.reply_to_comment`), visible under
the post, as distinct from `SendDMExecutor`'s Private Reply (which lands in
the commenter's DM inbox).

Composes `MetaCallGuard` (account + rate-limit — the same requirement
`SendDMExecutor` has) directly rather than routing through
`DeliveryManager`: that class's eligibility check (Meta's 7-day private-
messaging window) and `MessageDelivery` bookkeeping are both DM-specific
concepts that don't apply here — reusing it would mean either faking an
eligibility check that means nothing for a public reply, or carrying dead
parameters. Renders through the same shared `TemplateRenderer` +
`VariableResolver` as `SendDMExecutor`.

Usage & Limits Tracking, Phase 6: this executor previously had no
event/delivery-record bookkeeping of any kind (the original audit's
finding) — it now publishes `PublicReplySentEvent` on every attempt
(success or failure), mirroring `DeliveryManager`'s `DMSentEvent` publish,
and gates the attempt against the plan's `monthly_comments`/
`monthly_messages` flow limit the same way `SendDMExecutor` gates
`monthly_dm`.
"""

from app.core.free_tier import FREE_TIER_LIMITS
from app.services.exceptions import StepConfigError
from app.services.graph_client import InstagramGraphClient
from app.services.meta_call_guard import MetaCallGuard
from app.services.variable_resolver import VariableResolver
from app.services.workflow_context import WorkflowContext
from sendlo_shared.event_bus import EventPublisher, PublicReplySentEvent
from sendlo_shared.exceptions import UsageLimitExceededException
from sendlo_shared.logging.privacy import stored_error_text
from sendlo_shared.redis import RedisClient
from sendlo_shared.templates import TemplateRenderer
from sendlo_shared.usage import check_and_consume, release, resolve_usage_period


class PublicReplyExecutor:
    def __init__(
        self,
        *,
        graph_client: InstagramGraphClient,
        guard: MetaCallGuard,
        renderer: TemplateRenderer | None = None,
        resolver: VariableResolver | None = None,
        redis_client: RedisClient | None = None,
        event_publisher: EventPublisher | None = None,
    ) -> None:
        self._graph = graph_client
        self._guard = guard
        self._renderer = renderer or TemplateRenderer()
        self._resolver = resolver or VariableResolver()
        self._redis = redis_client
        self._events = event_publisher

    async def execute(self, context: WorkflowContext, step) -> None:
        template = step.config.get("message_template")
        if not template:
            raise StepConfigError("PUBLIC_REPLY step config is missing 'message_template'")

        execution = context.execution
        account = await self._guard.ensure_can_call(
            instagram_account_id=execution.instagram_account_id, user_id=execution.user_id
        )

        variables = self._resolver.resolve(execution, step)
        message = self._renderer.render(template, variables)

        # Usage & Limits Tracking, Phase 6: same reservation/fail-open
        # policy as SendDMExecutor's monthly_dm check - see that module's
        # docstring for the full reasoning. A gate rejection here means no
        # attempt was ever made against Meta, so no PublicReplySentEvent is
        # published for it (there's nothing to record an outcome for).
        period_id: str | None = None
        if self._redis is not None:
            user_id = str(execution.user_id)
            limits, period_id, period_end = await resolve_usage_period(
                self._redis, user_id, free_tier_default_limits=FREE_TIER_LIMITS
            )
            result = await check_and_consume(
                self._redis,
                user_id=user_id,
                metric_key="monthly_comments",
                limits=limits,
                period_id=period_id,
                period_end=period_end,
            )
            if not result.allowed:
                limit = limits.get("monthly_comments", 0)
                raise UsageLimitExceededException(
                    "Plan limit reached for monthly_comments", metric="monthly_comments", limit=limit, current=limit
                )

        try:
            reply_comment_id = await self._graph.reply_to_comment(
                comment_id=execution.comment_id, message=message, access_token=account.access_token
            )
        except Exception as exc:  # noqa: BLE001 - recorded below, then re-raised unchanged
            if self._redis is not None and period_id is not None:
                await release(
                    self._redis, user_id=str(execution.user_id), metric_key="monthly_comments", period_id=period_id
                )
            if self._events is not None:
                await self._events.publish(
                    PublicReplySentEvent(
                        automation_id=str(execution.automation_id),
                        user_id=str(execution.user_id),
                        instagram_account_id=str(execution.instagram_account_id),
                        comment_id=execution.comment_id,
                        success=False,
                        error_message=stored_error_text(exc),
                    )
                )
            raise

        if self._events is not None:
            await self._events.publish(
                PublicReplySentEvent(
                    automation_id=str(execution.automation_id),
                    user_id=str(execution.user_id),
                    instagram_account_id=str(execution.instagram_account_id),
                    comment_id=execution.comment_id,
                    reply_comment_id=reply_comment_id,
                    success=True,
                )
            )
