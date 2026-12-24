"""Phase M1 of moving existing automations onto the workflow engine:
creates a version-1 `Workflow` + single `SEND_DM` `WorkflowStep` for every
live, not-yet-migrated automation — via `WorkflowService.publish_workflow(
..., activate=False)`, which still publishes `WorkflowPublishedEvent` (so
instagram-service replicates it right away) but does NOT archive anything
or repoint `Automation.workflow_id`/`workflow_version`. Populate, don't
switch — the actual cutover (Phase M2) is a separate, deliberate step, and
production behavior for every automation is completely unchanged by
running this script.

Idempotent and safe to re-run: only automations with `workflow_id IS NULL`
are selected, so an automation already migrated (or already manually
published via the API) is never touched again.

Safety policy — read this before assuming "migrated" means "safe to cut
over": an automation is migrated only if every `{{token}}` in its
`message_template` is one `sendlo_shared.templates.WORKFLOW_SUPPORTED_VARIABLES`
lists (username/keyword/comment/link — the same set the legacy path
already renders, now also resolvable by instagram-service's
`VariableResolver`, see Milestone M1.5). An automation using an
Instagram-owned variable this resolver can't fill in yet (`creator_name`,
`media_caption`, ...) is skipped, not migrated, and reported by id so it
can be revisited once a media-aware step type adds that support.

Run `python -m app.scripts.validate_workflows` before and after this script.

    python -m app.scripts.migrate_automations_to_workflows
"""

import asyncio
import re

from sqlalchemy import select

from app.core.rabbitmq import event_publisher, rabbitmq_client
from app.core.redis import redis_client
from app.db.session import database
from app.models.automation import Automation
from app.repositories.automation_repository import AutomationRepository
from app.repositories.message_template_repository import MessageTemplateRepository
from app.repositories.workflow_repository import WorkflowRepository
from app.services.message_template_service import MessageTemplateService
from app.services.workflow_service import WorkflowService
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.templates import WORKFLOW_SUPPORTED_VARIABLES

logger = get_logger("automation-service.migrate_automations_to_workflows")

_TOKEN_PATTERN = re.compile(r"\{\{(\w+)\}\}")


def _uses_only_supported_variables(message_template: str) -> bool:
    tokens = set(_TOKEN_PATTERN.findall(message_template))
    return tokens.issubset(WORKFLOW_SUPPORTED_VARIABLES)


async def migrate_automations() -> dict[str, list[str]]:
    migrated: list[str] = []
    skipped: list[str] = []

    async with database.session_scope() as session:
        workflow_repo = WorkflowRepository(session)
        stmt = select(Automation).where(Automation.deleted_at.is_(None))
        automations = list(await session.scalars(stmt))

        workflow_service = WorkflowService(
            workflow_repo=workflow_repo,
            automation_repo=AutomationRepository(session),
            template_service=MessageTemplateService(template_repo=MessageTemplateRepository(session), redis_client=redis_client),
            event_publisher=event_publisher,
            redis_client=redis_client,
        )

        for automation in automations:
            # Re-run safety: `activate=False` never sets `Automation.workflow_id`
            # (that's the whole point — see this module's docstring), so
            # "already migrated" has to be checked by whether a Workflow row
            # already exists for this automation, not by that column. Without
            # this check, a second run would try to create a second ACTIVE
            # version while the first is still ACTIVE (activate=False never
            # archives it either), violating the DB's own partial unique index.
            if await workflow_repo.get_active_for_automation(automation.id) is not None:
                continue

            if not _uses_only_supported_variables(automation.message_template):
                skipped.append(str(automation.id))
                logger.info(
                    "migrate_automations.skipped_unsupported_variable",
                    extra={"automation_id": str(automation.id)},
                )
                continue

            workflow, _ = await workflow_service.publish_workflow(
                user_id=automation.user_id,
                automation_id=automation.id,
                steps=[
                    {
                        "step_order": 0,
                        "step_type": "SEND_DM",
                        "config": {
                            "message_template": automation.message_template,
                            "link": automation.link,
                        },
                    }
                ],
                activate=False,
            )
            migrated.append(str(automation.id))
            logger.info(
                "migrate_automations.migrated",
                extra={"automation_id": str(automation.id), "workflow_id": str(workflow.id)},
            )

    return {"migrated": migrated, "skipped": skipped}


async def main() -> None:
    await rabbitmq_client.connect()
    try:
        result = await migrate_automations()
    finally:
        await rabbitmq_client.close()
        await database.dispose()

    print(f"Migrated: {len(result['migrated'])}")
    print(f"Skipped (uses an unsupported variable, e.g. creator_name/media_caption): {len(result['skipped'])}")
    if result["skipped"]:
        print("Skipped automation IDs:")
        for automation_id in result["skipped"]:
            print(f"  {automation_id}")


if __name__ == "__main__":
    configure_logging("automation-service.migrate_automations_to_workflows", "INFO", protect_credentials=True)
    asyncio.run(main())
