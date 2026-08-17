"""Persistence for `Workflow`/`WorkflowStep`. Like `AutomationRepository`,
no versioning/publishing decisions live here — that's `WorkflowService`'s
job (which version number comes next, archiving the prior ACTIVE row,
computing the content hash, publishing the event). This layer only
persists whatever it's given.
"""

import uuid

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.automation import Automation
from app.models.enums import WorkflowStatus
from app.models.workflow import Workflow, WorkflowStep
from sendlo_shared.enums import StepType


class WorkflowRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(self, *, automation_id: uuid.UUID, version: int) -> Workflow:
        workflow = Workflow(automation_id=automation_id, version=version, status=WorkflowStatus.ACTIVE)
        self._session.add(workflow)
        await self._session.flush()
        return workflow

    async def create_steps(
        self,
        *,
        workflow_id: uuid.UUID,
        steps: list[dict],
    ) -> list[WorkflowStep]:
        """`steps` items: `{step_order, step_type, is_active, config, condition}`."""
        rows = [
            WorkflowStep(
                workflow_id=workflow_id,
                step_order=step["step_order"],
                step_type=StepType(step["step_type"]),
                is_active=step.get("is_active", True),
                config=step.get("config", {}),
                condition=step.get("condition"),
            )
            for step in steps
        ]
        self._session.add_all(rows)
        await self._session.flush()
        return sorted(rows, key=lambda row: row.step_order)

    async def get_active_for_automation(self, automation_id: uuid.UUID) -> Workflow | None:
        stmt = select(Workflow).where(
            Workflow.automation_id == automation_id, Workflow.status == WorkflowStatus.ACTIVE
        )
        return await self._session.scalar(stmt)

    async def get_by_id(self, workflow_id: uuid.UUID) -> Workflow | None:
        return await self._session.scalar(select(Workflow).where(Workflow.id == workflow_id))

    async def list_versions_for_automation(self, automation_id: uuid.UUID) -> list[Workflow]:
        stmt = (
            select(Workflow)
            .where(Workflow.automation_id == automation_id)
            .order_by(Workflow.version.desc())
        )
        return list(await self._session.scalars(stmt))

    async def get_steps_for_workflow(self, workflow_id: uuid.UUID) -> list[WorkflowStep]:
        stmt = (
            select(WorkflowStep)
            .where(WorkflowStep.workflow_id == workflow_id)
            .order_by(WorkflowStep.step_order)
        )
        return list(await self._session.scalars(stmt))

    async def count_active_for_user(self, user_id: uuid.UUID) -> int:
        """Usage & Limits Tracking, Phase 5: the `active_workflows`
        resource-count limit - `Workflow` has no `user_id` of its own
        (versions are scoped to `automation_id`), so this joins through
        `Automation` to reach the owning user, same relationship
        `AutomationMatcher` already traverses the other direction."""
        stmt = (
            select(func.count())
            .select_from(Workflow)
            .join(Automation, Automation.id == Workflow.automation_id)
            .where(Automation.user_id == user_id, Workflow.status == WorkflowStatus.ACTIVE)
        )
        return int(await self._session.scalar(stmt) or 0)

    async def archive(self, workflow: Workflow) -> None:
        workflow.status = WorkflowStatus.ARCHIVED
        await self._session.flush()

    # ------------------------------------------------------------------
    # User hard-delete saga (Super Admin Control Plane project, Part
    # C1/H5) — used only by `AdminPurgeService.purge_user`. Must run in
    # this order relative to `AutomationRepository`'s own purge methods:
    # (1) `AutomationRepository.clear_workflow_links_for_user`, (2) this
    # class's `delete_steps_for_user`, (3) this class's `delete_for_user`,
    # (4) `AutomationRepository.delete_for_user` — see
    # `AdminPurgeService.purge_user` for why.
    # ------------------------------------------------------------------
    async def delete_steps_for_user(self, user_id: uuid.UUID) -> int:
        workflow_ids = select(Workflow.id).join(Automation, Automation.id == Workflow.automation_id).where(
            Automation.user_id == user_id
        )
        result = await self._session.execute(delete(WorkflowStep).where(WorkflowStep.workflow_id.in_(workflow_ids)))
        await self._session.flush()
        return result.rowcount or 0

    async def delete_for_user(self, user_id: uuid.UUID) -> int:
        automation_ids = select(Automation.id).where(Automation.user_id == user_id)
        result = await self._session.execute(delete(Workflow).where(Workflow.automation_id.in_(automation_ids)))
        await self._session.flush()
        return result.rowcount or 0
