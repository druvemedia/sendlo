"""The `HIDE_COMMENT` step's `StepExecutor` — hides the triggering comment
(`InstagramGraphClient.hide_comment`). The first executor with no message
content at all: no `TemplateRenderer`, no `VariableResolver`, no
`step.config` requirement — "hide the comment that triggered this
execution" needs nothing beyond `execution.comment_id` and a connected
account. Proves `StepExecutor`'s protocol doesn't assume every step sends
text, same as `WorkflowEngine` needing no changes to support this step type.
"""

from app.services.graph_client import InstagramGraphClient
from app.services.meta_call_guard import MetaCallGuard
from app.services.workflow_context import WorkflowContext


class HideCommentExecutor:
    def __init__(self, *, graph_client: InstagramGraphClient, guard: MetaCallGuard) -> None:
        self._graph = graph_client
        self._guard = guard

    async def execute(self, context: WorkflowContext, step) -> None:
        execution = context.execution
        account = await self._guard.ensure_can_call(
            instagram_account_id=execution.instagram_account_id, user_id=execution.user_id
        )
        await self._graph.hide_comment(comment_id=execution.comment_id, access_token=account.access_token)
