"""Throwaway: creates a SECOND automation (keyword "test2") on the same real
account, also SEND_DM -> WAIT_FOR_MESSAGE -> SEND_DM, to live-verify the
concurrency guard: the same real commenter triggering both should have the
second WAIT_FOR_MESSAGE rejected (one WAITING execution per
(instagram_account_id, recipient_id)).
"""

import asyncio
import uuid

from app.core.rabbitmq import event_publisher, rabbitmq_client
from app.core.redis import redis_client
from app.db.session import database
from app.models.enums import MatchType
from app.repositories.automation_repository import AutomationRepository
from app.repositories.message_template_repository import MessageTemplateRepository
from app.repositories.workflow_repository import WorkflowRepository
from app.services.message_template_service import MessageTemplateService
from app.services.workflow_service import WorkflowService
from sendlo_shared.validators import normalize_keyword, sanitize_text

USER_ID = uuid.UUID("96d108b9-f74b-4919-811b-f69a99520f7b")
INSTAGRAM_ACCOUNT_ID = uuid.UUID("28701013-666e-4632-9bc1-5577cd1162ab")
KEYWORD = "test2"


async def main() -> None:
    await rabbitmq_client.connect()

    async with database.session_scope() as session:
        automations = AutomationRepository(session)
        keyword = sanitize_text(KEYWORD)
        normalized_keyword = normalize_keyword(keyword)
        automation = await automations.create(
            user_id=USER_ID,
            instagram_account_id=INSTAGRAM_ACCOUNT_ID,
            keyword=keyword,
            normalized_keyword=normalized_keyword,
            message_template="(unused - workflow-driven)",
            match_type=MatchType.CONTAINS,
        )
        print(f"Created automation: {automation.id}")

        workflow_service = WorkflowService(
            workflow_repo=WorkflowRepository(session),
            automation_repo=automations,
            template_service=MessageTemplateService(template_repo=MessageTemplateRepository(session), redis_client=redis_client),
            event_publisher=event_publisher,
            redis_client=redis_client,
        )
        workflow, steps = await workflow_service.publish_workflow(
            user_id=USER_ID,
            automation_id=automation.id,
            steps=[
                {
                    "step_order": 0,
                    "step_type": "SEND_DM",
                    "config": {"message_template": "This is automation #2 - reply anything!"},
                },
                {"step_order": 1, "step_type": "WAIT_FOR_MESSAGE", "config": {"timeout_hours": 0.0833}},
                {
                    "step_order": 2,
                    "step_type": "SEND_DM",
                    "config": {"message_template": "Automation #2 resumed (this should NOT happen if concurrent)."},
                },
            ],
        )
        print(f"Published workflow: id={workflow.id} version={workflow.version} steps={len(steps)}")
        print(f"automation_id={automation.id}")

    await rabbitmq_client.close()
    await database.dispose()


if __name__ == "__main__":
    asyncio.run(main())
