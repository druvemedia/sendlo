"""Phase M2 of moving existing automations onto the workflow engine: the
actual cutover. Repoints `Automation.workflow_id`/`workflow_version` at
each automation's already-migrated (Phase M1), already-ACTIVE `Workflow`
version via `WorkflowService.cutover_to_existing_workflow` — no new
`Workflow` row is created and no new event is published (the version was
already replicated when Phase M1 published it). From the moment this
commits, new comment matches for that automation flow through the
workflow engine (`automation_matched_consumer`'s `event.workflow_id is not
None` branch) instead of the legacy `MessageDelivery` path — the legacy
code itself is untouched and still runs for every automation not yet cut
over.

Supports batched rollout (`--limit N`), exactly as recommended before
running this against anything with real traffic: cut over a small batch,
run `validate_workflows.py`, compare workflow executions against legacy
deliveries for a while, then cut over the next batch. Re-running only ever
selects automations still on `workflow_id IS NULL` that already have a
migrated workflow — an already-cutover automation is never touched again,
and one with no migrated workflow yet (Phase M1 hasn't reached it, or it
was skipped for using an unsupported variable) is reported separately, not
silently skipped forever.

    python -m app.scripts.cutover_workflows --limit 5
    python -m app.scripts.cutover_workflows            # no limit = all eligible
"""

import argparse
import asyncio

from sqlalchemy import select

from app.core.rabbitmq import event_publisher
from app.core.redis import redis_client
from app.db.session import database
from app.models.automation import Automation
from app.repositories.automation_repository import AutomationRepository
from app.repositories.message_template_repository import MessageTemplateRepository
from app.repositories.workflow_repository import WorkflowRepository
from app.services.message_template_service import MessageTemplateService
from app.services.workflow_service import WorkflowService
from sendlo_shared.logging import configure_logging, get_logger

logger = get_logger("automation-service.cutover_workflows")


async def cutover_workflows(*, limit: int | None = None) -> dict[str, list[str]]:
    cutover: list[str] = []
    skipped_no_workflow: list[str] = []

    async with database.session_scope() as session:
        workflow_repo = WorkflowRepository(session)
        workflow_service = WorkflowService(
            workflow_repo=workflow_repo,
            automation_repo=AutomationRepository(session),
            # unused by cutover_to_existing_workflow, kept for a consistent constructor
            template_service=MessageTemplateService(template_repo=MessageTemplateRepository(session), redis_client=redis_client),
            event_publisher=event_publisher,
            redis_client=redis_client,
        )

        stmt = select(Automation).where(
            Automation.deleted_at.is_(None), Automation.workflow_id.is_(None)
        )
        automations = list(await session.scalars(stmt))

        for automation in automations:
            if limit is not None and len(cutover) >= limit:
                break

            active_workflow = await workflow_repo.get_active_for_automation(automation.id)
            if active_workflow is None:
                # Phase M1 hasn't migrated this one yet (never run, or it
                # was skipped for using an unsupported variable) — nothing
                # to cut over to.
                skipped_no_workflow.append(str(automation.id))
                continue

            await workflow_service.cutover_to_existing_workflow(automation_id=automation.id)
            cutover.append(str(automation.id))
            logger.info(
                "cutover_workflows.cutover",
                extra={"automation_id": str(automation.id), "workflow_id": str(active_workflow.id)},
            )

    return {"cutover": cutover, "skipped_no_workflow": skipped_no_workflow}


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--limit", type=int, default=None, help="Cut over at most this many automations (default: all eligible)."
    )
    args = parser.parse_args()

    result = await cutover_workflows(limit=args.limit)
    await database.dispose()

    print(f"Cut over: {len(result['cutover'])}")
    print(f"Skipped (no migrated workflow yet — run migrate_automations_to_workflows first): "
          f"{len(result['skipped_no_workflow'])}")
    if result["skipped_no_workflow"]:
        print("Skipped automation IDs:")
        for automation_id in result["skipped_no_workflow"]:
            print(f"  {automation_id}")


if __name__ == "__main__":
    configure_logging("automation-service.cutover_workflows", "INFO", protect_credentials=True)
    asyncio.run(main())
