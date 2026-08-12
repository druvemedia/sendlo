"""Throwaway: republishes the live test workflow with a Button Template on
the first SEND_DM (postback button) and WAIT_FOR_MESSAGE configured to
accept both MESSAGE and POSTBACK interactions - the full interactive-buttons
feature, end to end.
"""

import asyncio
import uuid

from app.core.rabbitmq import event_publisher, rabbitmq_client
from app.core.redis import redis_client
from app.db.session import database
from app.repositories.automation_repository import AutomationRepository
from app.repositories.message_template_repository import MessageTemplateRepository
from app.repositories.workflow_repository import WorkflowRepository
from app.services.message_template_service import MessageTemplateService
from app.services.workflow_service import WorkflowService

USER_ID = uuid.UUID("96d108b9-f74b-4919-811b-f69a99520f7b")
AUTOMATION_ID = uuid.UUID("9dafcc96-1422-4e59-a85c-471d8e68ea90")


async def main() -> None:
    await rabbitmq_client.connect()
    async with database.session_scope() as session:
        workflow_service = WorkflowService(
            workflow_repo=WorkflowRepository(session),
            automation_repo=AutomationRepository(session),
            template_service=MessageTemplateService(template_repo=MessageTemplateRepository(session), redis_client=redis_client),
            event_publisher=event_publisher,
            redis_client=redis_client,
        )
        workflow, steps = await workflow_service.publish_workflow(
            user_id=USER_ID,
            automation_id=AUTOMATION_ID,
            steps=[
                {
                    "step_order": 0,
                    "step_type": "SEND_DM",
                    "config": {
                        "message_template": "Follow us to unlock your guide!",
                        "buttons": [
                            {"type": "postback", "title": "I've Followed You", "payload": "confirm_follow"}
                        ],
                    },
                },
                {
                    "step_order": 1,
                    "step_type": "WAIT_FOR_MESSAGE",
                    "config": {"timeout_hours": 0.0833, "interaction_types": ["MESSAGE", "POSTBACK"]},
                },
                {
                    "step_order": 2,
                    "step_type": "SEND_DM",
                    "config": {"message_template": "\U0001F389 Success! Your button tap resumed the workflow."},
                },
            ],
        )
        print(f"Republished workflow: id={workflow.id} version={workflow.version} steps={len(steps)}")
    await rabbitmq_client.close()
    await database.dispose()


if __name__ == "__main__":
    asyncio.run(main())
