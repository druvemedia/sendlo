"""One step of admin-service's cross-service user hard-delete saga
(Super Admin Control Plane project — see
`docs/SUPER_ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md` Part C1/H5).
Automations/workflows/message-templates are creator-owned, non-financial
content: SERVICE DELETE, not RETENTION.

Ordering matters because of a two-table FK cycle: `Workflow.automation_id`
FKs to `Automation`, and `Automation.workflow_id` FKs back to `Workflow`
(nullable — "which published version currently runs"). Deleting either
table first, without breaking the cycle, raises a foreign-key violation.
The safe order:

  1. Null out `Automation.workflow_id`/`workflow_version` for this user
     (breaks the Automation -> Workflow direction of the cycle)
  2. Delete `WorkflowStep` rows (children of `Workflow`, no dependents)
  3. Delete `Workflow` rows (now nothing references them)
  4. Delete `Automation` rows (now nothing references them)
  5. Delete `MessageTemplate` rows (standalone, no ordering dependency)

Idempotent: repeating this for a user with nothing left to delete is a
safe no-op (every step is a bulk `DELETE ... WHERE user_id = ...`, which
naturally affects zero rows if already run) — required so a saga step can
be safely retried after a partial failure elsewhere in the saga.
"""

import uuid

from app.repositories.automation_repository import AutomationRepository
from app.repositories.message_template_repository import MessageTemplateRepository
from app.repositories.workflow_repository import WorkflowRepository


class AdminPurgeService:
    def __init__(
        self,
        *,
        automation_repo: AutomationRepository,
        workflow_repo: WorkflowRepository,
        message_template_repo: MessageTemplateRepository,
    ) -> None:
        self._automations = automation_repo
        self._workflows = workflow_repo
        self._message_templates = message_template_repo

    async def purge_user(self, user_id: uuid.UUID) -> dict[str, int]:
        await self._automations.clear_workflow_links_for_user(user_id)
        steps_deleted = await self._workflows.delete_steps_for_user(user_id)
        workflows_deleted = await self._workflows.delete_for_user(user_id)
        automations_deleted = await self._automations.delete_for_user(user_id)
        templates_deleted = await self._message_templates.delete_for_user(user_id)
        return {
            "automations_deleted": automations_deleted,
            "workflows_deleted": workflows_deleted,
            "workflow_steps_deleted": steps_deleted,
            "message_templates_deleted": templates_deleted,
        }
