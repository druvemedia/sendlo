"""Executes the action side of a matched automation.

Milestone 7 scope: the only action is `SEND_DM`, and "executing" it means
publishing `AutomationMatchedEvent` for Milestone 8's DM-sending consumer to
pick up — this service never calls Meta directly (see the architecture-wide
"instagram-service is the only thing that talks to Meta" rule).

`dry_run` short-circuits before publishing: the event is still constructed
(so the caller can log/return exactly what *would* have been sent) but
`EventPublisher.publish` is never called.
"""

from dataclasses import dataclass
from datetime import datetime

from sendlo_shared.event_bus import AutomationMatchedEvent, EventPublisher
from sendlo_shared.logging import get_logger

logger = get_logger("automation-service.action_executor")


@dataclass
class SendDMAction:
    automation_id: str
    user_id: str
    instagram_account_id: str
    recipient_id: str
    comment_id: str
    comment_created_at: datetime
    matched_keyword: str
    message: str
    link: str | None
    dry_run: bool
    correlation_id: str | None = None
    workflow_id: str | None = None
    workflow_version: int | None = None
    commenter_username: str | None = None
    comment_text: str | None = None


class ActionExecutor:
    def __init__(self, event_publisher: EventPublisher) -> None:
        self._events = event_publisher

    async def execute(self, action: SendDMAction) -> AutomationMatchedEvent:
        event = AutomationMatchedEvent(
            correlation_id=action.correlation_id,
            automation_id=action.automation_id,
            user_id=action.user_id,
            instagram_account_id=action.instagram_account_id,
            comment_id=action.comment_id,
            comment_created_at=action.comment_created_at,
            recipient_id=action.recipient_id,
            matched_keyword=action.matched_keyword,
            message=action.message,
            link=action.link,
            dry_run=action.dry_run,
            workflow_id=action.workflow_id,
            workflow_version=action.workflow_version,
            commenter_username=action.commenter_username,
            comment_text=action.comment_text,
        )

        if action.dry_run:
            logger.info(
                "automation.matched.dry_run",
                extra={
                    "automation_id": action.automation_id,
                    "event_id": event.event_id,
                    "dry_run": True,
                },
            )
            return event

        await self._events.publish(event)
        logger.info(
            "automation.matched.published",
            extra={"automation_id": action.automation_id, "event_id": event.event_id},
        )
        return event
