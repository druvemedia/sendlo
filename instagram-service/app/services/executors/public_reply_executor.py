"""The `PUBLIC_REPLY` step's `StepExecutor` — posts a public reply to the
triggering comment (`InstagramGraphClient.reply_to_comment`), visible under
the post, as distinct from `SendDMExecutor`'s Private Reply (which lands in
the commenter's DM inbox).

Composes `MetaCallGuard` (account + rate-limit — the same requirement
`SendDMExecutor` has) directly rather than routing through
`DeliveryManager`: that class's eligibility check (Meta's 7-day private-
messaging window) and `MessageDelivery`/`DMSentEvent` bookkeeping are both
DM-specific concepts that don't apply here — reusing it would mean either
faking an eligibility check that means nothing for a public reply, or
carrying dead parameters. Renders through the same shared
`TemplateRenderer` + `VariableResolver` as `SendDMExecutor`.
"""

from app.services.graph_client import InstagramGraphClient
from app.services.meta_call_guard import MetaCallGuard
from app.services.variable_resolver import VariableResolver
from app.services.workflow_context import WorkflowContext
from sendlo_shared.templates import TemplateRenderer


class PublicReplyExecutor:
    def __init__(
        self,
        *,
        graph_client: InstagramGraphClient,
        guard: MetaCallGuard,
        renderer: TemplateRenderer | None = None,
        resolver: VariableResolver | None = None,
    ) -> None:
        self._graph = graph_client
        self._guard = guard
        self._renderer = renderer or TemplateRenderer()
        self._resolver = resolver or VariableResolver()

    async def execute(self, context: WorkflowContext, step) -> None:
        template = step.config.get("message_template")
        if not template:
            raise ValueError("PUBLIC_REPLY step config is missing 'message_template'")

        execution = context.execution
        account = await self._guard.ensure_can_call(
            instagram_account_id=execution.instagram_account_id, user_id=execution.user_id
        )

        variables = self._resolver.resolve(execution, step)
        message = self._renderer.render(template, variables)

        await self._graph.reply_to_comment(
            comment_id=execution.comment_id, message=message, access_token=account.access_token
        )
