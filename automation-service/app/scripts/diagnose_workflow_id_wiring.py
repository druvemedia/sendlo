"""Throwaway diagnostic: publishes a synthetic CommentReceivedEvent for the
live WAIT_FOR_MESSAGE test automation and prints the raw AutomationMatchedEvent
it produces, to check whether workflow_id is actually populated.
"""

import asyncio
import uuid

from app.core.rabbitmq import event_publisher, rabbitmq_client
from sendlo_shared.event_bus import AutomationMatchedEvent, CommentReceivedEvent, EventConsumer

INSTAGRAM_ACCOUNT_ID = "28701013-666e-4632-9bc1-5577cd1162ab"


async def main() -> None:
    await rabbitmq_client.connect()
    consumer = EventConsumer(rabbitmq_client)
    received = []

    async def handler(event):
        received.append(event)

    await consumer.consume(
        queue_name=f"diagnose-{uuid.uuid4().hex[:8]}",
        routing_keys=["automation.matched"],
        handler=handler,
    )

    event = CommentReceivedEvent(
        instagram_account_id=INSTAGRAM_ACCOUNT_ID,
        media_id="diagnostic-media",
        comment_id=f"diag-{uuid.uuid4().hex[:8]}",
        commenter_instagram_id="diagnostic-fan",
        comment_text="test",
        commenter_username="diagnostic_user",
    )
    await event_publisher.publish(event)
    await asyncio.sleep(1.5)

    if not received:
        print("NO AutomationMatchedEvent received at all")
    else:
        matched: AutomationMatchedEvent = received[0]
        print(f"automation_id={matched.automation_id}")
        print(f"workflow_id={matched.workflow_id!r}")
        print(f"workflow_version={matched.workflow_version!r}")
        print(f"raw model_dump={matched.model_dump()}")

    await rabbitmq_client.close()


if __name__ == "__main__":
    asyncio.run(main())
