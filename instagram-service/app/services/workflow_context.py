"""`WorkflowContext` — the concrete context type `StepExecutor` implementations
in this service operate on. Deliberately thin for now: just the execution
row itself, which already carries everything a SEND_DM step needs
(recipient_id, comment_id, comment_created_at, instagram_account_id,
user_id). Grows only when a concrete executor actually needs more (e.g.
creator/media data once a PUBLIC_REPLY or media-aware step exists) — not
speculatively ahead of that.
"""

from dataclasses import dataclass

from app.models.workflow_execution import WorkflowExecution


@dataclass
class WorkflowContext:
    execution: WorkflowExecution
