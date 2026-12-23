"""Puts WhatsApp events the outbox worker gave up on (`FAILED`) back to `PENDING` once they can be delivered.

Safe to repeat: only rows that are still FAILED change, whatsapp-service ignores a message it already stored, and
events whose number still can't be routed are left alone. Events past the retention period are neither counted nor
requeued, even before the clean-up has reached them. Instagram events are never touched.
"""

from datetime import datetime

from app.core.config import Settings
from app.repositories.event_repository import EventRepository
from app.services.whatsapp_retention import retention_cutoff
from app.services.whatsapp_routing import resolve_whatsapp_account
from sendlo_shared.redis import RedisClient


class WhatsAppRequeueService:
    def __init__(self, *, event_repo: EventRepository, redis_client: RedisClient, settings: Settings) -> None:
        self._events = event_repo
        self._redis = redis_client
        self._settings = settings

    async def requeue(
        self,
        *,
        phone_number_ids: list[str] | None,
        created_from: datetime | None,
        created_to: datetime | None,
        include_disconnected: bool,
        limit: int,
        dry_run: bool,
    ) -> dict:
        filters = {
            "phone_number_ids": phone_number_ids,
            "created_from": created_from,
            "created_to": created_to,
            "include_disconnected": include_disconnected,
            "received_after": retention_cutoff(self._settings),
        }
        failed_by_number = await self._events.count_failed_whatsapp_by_number(**filters)
        routable = []
        for number in failed_by_number:
            entry, _ = await resolve_whatsapp_account(self._redis, number)
            if entry is not None:
                routable.append(number)

        filters["phone_number_ids"] = routable
        events = await self._events.lock_failed_whatsapp(**filters, limit=limit) if routable else []
        if not dry_run:
            await self._events.requeue(events)
        return {
            "failed": sum(failed_by_number.values()),
            "failed_not_routable": sum(n for number, n in failed_by_number.items() if number not in routable),
            "requeued": 0 if dry_run else len(events),
            "event_ids": [str(event.id) for event in events],
        }
