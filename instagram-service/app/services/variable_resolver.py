"""Minimal `{{token}}` variable resolution for the workflow engine —
Milestone M1.5. Scope is deliberately narrow: only the variables the
*legacy* execution path already supports and that are available without
ever calling back to automation-service or Meta:

    username -> WorkflowExecution.commenter_username
    keyword  -> WorkflowExecution.matched_keyword
    comment  -> WorkflowExecution.comment_text
    link     -> the step's own config (a workflow-definition property, fixed
                 at publish time — not per-match data, so it doesn't belong
                 on WorkflowExecution; see that model's docstring)

Instagram-owned variables (`creator_name`, `media_caption`, ...) are
explicitly out of scope until a media-aware step type needs them — this
resolver's whole job is behavioral parity with today's legacy templates,
not a general-purpose variable system.
"""

from app.models.workflow_execution import WorkflowExecution
from app.models.workflow_execution_step import WorkflowExecutionStep
from sendlo_shared.templates import WORKFLOW_SUPPORTED_VARIABLES

# Re-exported for local readability — the canonical set lives in shared-lib
# so automation-service's migration script can never drift from what this
# resolver actually implements.
SUPPORTED_VARIABLES = WORKFLOW_SUPPORTED_VARIABLES


class VariableResolver:
    def resolve(self, execution: WorkflowExecution, step: WorkflowExecutionStep) -> dict[str, str | None]:
        return {
            "username": execution.commenter_username,
            "keyword": execution.matched_keyword,
            "comment": execution.comment_text,
            "link": step.config.get("link"),
        }
