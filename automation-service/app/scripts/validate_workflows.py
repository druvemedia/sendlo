"""One-off operational script: checks the internal consistency of every
`workflows`/`workflow_steps` row in the database. Meant to be run both
before and after `migrate_automations_to_workflows.py` — a clean run
before migration confirms nothing already-published is malformed; a clean
run after confirms the migration itself didn't create anything malformed.

Checks (per automation/workflow):
  - at most one ACTIVE workflow version (the DB's own partial unique index
    already enforces this — checked again here defensively, e.g. in case
    of a direct manual DB edit bypassing the ORM)
  - step_order values are contiguous from 0, with no duplicates
  - an ACTIVE workflow has at least one active (is_active=True) step
  - every step's step_type is a value the shared `StepType` enum recognizes

Post-cutover integrity checks (Milestone M2, per automation that has
`workflow_id` set):
  - dangling workflow_id: points at a `Workflow` row that doesn't exist
    (the DB's own FK already makes this impossible via the ORM — checked
    anyway in case of a raw SQL edit bypassing it, same defensive posture
    as the ACTIVE-count check above)
  - inactive referenced workflow: `workflow_id` points at a row that is
    ARCHIVED, not ACTIVE — an automation should only ever point at the
    version currently ACTIVE in its own lineage; pointing at an archived
    one means a cutover or a later `publish_workflow` call didn't repoint
    it correctly
  - version mismatch: the denormalized `Automation.workflow_version` no
    longer matches the referenced `Workflow.version` — these are cached
    together specifically so `AutomationMatchedEvent` doesn't need a join
    at match time; if they drift, that cache is stale

Not checked (deferred, per explicit product decision): whether a step's
`config` references a message template that still exists — no step
references templates by id yet, so there's nothing to validate there today.

    python -m app.scripts.validate_workflows
"""

import asyncio
import sys
import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import database
from app.models.automation import Automation
from app.models.enums import WorkflowStatus
from app.models.workflow import Workflow, WorkflowStep
from sendlo_shared.enums import StepType
from sendlo_shared.logging import configure_logging, get_logger

logger = get_logger("automation-service.validate_workflows")


@dataclass
class ValidationIssue:
    automation_id: str
    workflow_id: str
    message: str


async def validate_workflows(session: AsyncSession) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []

    workflows = list(await session.scalars(select(Workflow)))

    by_automation: dict[uuid.UUID, list[Workflow]] = {}
    for workflow in workflows:
        by_automation.setdefault(workflow.automation_id, []).append(workflow)

    for automation_id, versions in by_automation.items():
        active_versions = [w for w in versions if w.status == WorkflowStatus.ACTIVE]
        if len(active_versions) > 1:
            issues.append(
                ValidationIssue(
                    automation_id=str(automation_id),
                    workflow_id=",".join(str(w.id) for w in active_versions),
                    message=f"{len(active_versions)} ACTIVE versions found (expected at most 1)",
                )
            )

    for workflow in workflows:
        steps_stmt = (
            select(WorkflowStep)
            .where(WorkflowStep.workflow_id == workflow.id)
            .order_by(WorkflowStep.step_order)
        )
        steps = list(await session.scalars(steps_stmt))
        orders = [step.step_order for step in steps]

        if len(orders) != len(set(orders)):
            issues.append(
                ValidationIssue(
                    automation_id=str(workflow.automation_id),
                    workflow_id=str(workflow.id),
                    message=f"duplicate step_order values: {orders}",
                )
            )
        elif orders != list(range(len(orders))):
            issues.append(
                ValidationIssue(
                    automation_id=str(workflow.automation_id),
                    workflow_id=str(workflow.id),
                    message=f"step_order not contiguous from 0: {orders}",
                )
            )

        if workflow.status == WorkflowStatus.ACTIVE and steps and not any(s.is_active for s in steps):
            issues.append(
                ValidationIssue(
                    automation_id=str(workflow.automation_id),
                    workflow_id=str(workflow.id),
                    message="no active steps (an execution created from this version would complete with no work)",
                )
            )

        for step in steps:
            if not isinstance(step.step_type, StepType):
                issues.append(
                    ValidationIssue(
                        automation_id=str(workflow.automation_id),
                        workflow_id=str(workflow.id),
                        message=f"unsupported step_type: {step.step_type!r}",
                    )
                )

    workflows_by_id = {workflow.id: workflow for workflow in workflows}
    cutover_stmt = select(Automation).where(Automation.workflow_id.is_not(None))
    for automation in await session.scalars(cutover_stmt):
        referenced = workflows_by_id.get(automation.workflow_id)
        if referenced is None:
            issues.append(
                ValidationIssue(
                    automation_id=str(automation.id),
                    workflow_id=str(automation.workflow_id),
                    message="dangling workflow_id: referenced Workflow row does not exist",
                )
            )
            continue

        if referenced.status != WorkflowStatus.ACTIVE:
            issues.append(
                ValidationIssue(
                    automation_id=str(automation.id),
                    workflow_id=str(referenced.id),
                    message=f"workflow_id points at a {referenced.status.value} version, not the ACTIVE one",
                )
            )

        if automation.workflow_version != referenced.version:
            issues.append(
                ValidationIssue(
                    automation_id=str(automation.id),
                    workflow_id=str(referenced.id),
                    message=(
                        f"workflow_version mismatch: automation says "
                        f"{automation.workflow_version}, workflow row is actually version {referenced.version}"
                    ),
                )
            )

    return issues


async def main() -> int:
    async with database.session_scope() as session:
        issues = await validate_workflows(session)
    await database.dispose()

    if not issues:
        logger.info("validate_workflows.ok")
        print("All workflows valid — no issues found.")
        return 0

    for issue in issues:
        logger.error(
            "validate_workflows.issue",
            extra={
                "automation_id": issue.automation_id,
                "workflow_id": issue.workflow_id,
                "message": issue.message,
            },
        )
        print(f"ISSUE automation={issue.automation_id} workflow={issue.workflow_id}: {issue.message}")

    print(f"\n{len(issues)} issue(s) found.")
    return 1


if __name__ == "__main__":
    configure_logging("automation-service.validate_workflows", "INFO", protect_credentials=True)
    sys.exit(asyncio.run(main()))
