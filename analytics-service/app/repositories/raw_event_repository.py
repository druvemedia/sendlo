"""Persistence for `RawEvent` — the immutable event store. See
`app/models/raw_event.py`'s docstring for the immutability contract this
repository upholds: `record()` is the only write path, and it only ever
inserts, never updates.
"""

from datetime import date, datetime, time, timezone

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.raw_event import RawEvent
from app.services.event_mapper import EventDimensions
from app.services.purged_subjects import names_a_purged_subject
from sendlo_shared.event_bus import BaseEvent
from sendlo_shared.logging import get_logger

logger = get_logger("analytics-service.raw_event_repository")


class RawEventRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def record(self, event: BaseEvent, dimensions: EventDimensions) -> bool:
        """Insert `event` as a new `raw_events` row. Returns `False` (a
        no-op, not an error) if `event.event_id` already exists — the
        durable half of this service's idempotency guarantee, alongside
        `EventConsumer`'s Redis pre-check (see `RawEvent`'s docstring).

        Also `False` when the event names a user purged by account deletion
        (`app/services/purged_subjects.py`): a late or replayed event must
        never recreate that user's personal data.
        """
        payload = event.model_dump(mode="json")
        if await names_a_purged_subject(
            self._session,
            (dimensions.workspace_id, dimensions.actor_id, dimensions.entity_id, payload.get("user_id")),
        ):
            logger.info("raw_event.dropped_purged_subject", extra={"event_name": event.event_name})
            return False
        stmt = (
            pg_insert(RawEvent)
            .values(
                event_id=event.event_id,
                event_name=event.event_name,
                event_version=event.event_version,
                occurred_at=event.occurred_at,
                ingested_at=datetime.now(timezone.utc),
                actor_type=dimensions.actor_type,
                actor_id=dimensions.actor_id,
                workspace_id=dimensions.workspace_id,
                product="sendlo",
                product_area=dimensions.product_area,
                channel=dimensions.channel,
                channel_account_id=dimensions.channel_account_id,
                source=dimensions.source,
                entity_type=dimensions.entity_type,
                entity_id=dimensions.entity_id,
                properties=payload,
                event_metadata={"correlation_id": event.correlation_id},
            )
            .on_conflict_do_nothing(index_elements=["event_id"])
            .returning(RawEvent.id)
        )
        result = await self._session.execute(stmt)
        await self._session.flush()
        return result.first() is not None

    async def record_client_event(
        self,
        *,
        event_id: str,
        event_name: str,
        occurred_at: datetime,
        workspace_id: str,
        actor_id: str,
        properties: dict,
        platform: str,
    ) -> bool:
        """Client-side (web/mobile) product event — see
        `app/services/client_event_service.py` for the allowlist and the
        "never business-critical" rule `product_area="product_usage"`
        exists to uphold. Refused (`False`) for a purged subject, like `record`."""
        if await names_a_purged_subject(self._session, (workspace_id, actor_id, properties.get("user_id"))):
            logger.info("raw_event.dropped_purged_subject", extra={"event_name": event_name})
            return False
        stmt = (
            pg_insert(RawEvent)
            .values(
                event_id=event_id,
                event_name=event_name,
                event_version=1,
                occurred_at=occurred_at,
                ingested_at=datetime.now(timezone.utc),
                actor_type="USER",
                actor_id=actor_id,
                workspace_id=workspace_id,
                product="sendlo",
                product_area="product_usage",
                channel=None,
                channel_account_id=None,
                source=f"client:{platform}",
                entity_type=None,
                entity_id=None,
                properties=properties,
                event_metadata={"platform": platform},
            )
            .on_conflict_do_nothing(index_elements=["event_id"])
            .returning(RawEvent.id)
        )
        result = await self._session.execute(stmt)
        await self._session.flush()
        return result.first() is not None

    async def get_for_day(self, day: date, *, event_names: list[str] | None = None) -> list[RawEvent]:
        """All rows whose `occurred_at` falls within `day`, UTC boundaries.
        Used by the aggregation worker — bounded to one day at a time, same
        cost profile as every other daily rollup in this codebase."""
        start = datetime.combine(day, time.min, tzinfo=timezone.utc)
        end = datetime.combine(day, time.max, tzinfo=timezone.utc)
        stmt = select(RawEvent).where(RawEvent.occurred_at >= start, RawEvent.occurred_at <= end)
        if event_names is not None:
            stmt = stmt.where(RawEvent.event_name.in_(event_names))
        stmt = stmt.order_by(RawEvent.occurred_at.asc())
        return list((await self._session.scalars(stmt)).all())

    async def get_subscription_lifecycle_events_up_to(self, cutoff: datetime) -> list[RawEvent]:
        """Every `subscription.*` lifecycle event up to and including
        `cutoff`, across all time — the aggregation worker derives each
        subscription's status/amount "as of" a given date by taking the
        latest of these per `entity_id` (subscription_id). Bounded by total
        subscription count, not event volume — fine at current scale (see
        the approved plan's explicit "don't overbuild" scoping)."""
        stmt = (
            select(RawEvent)
            .where(
                RawEvent.event_name.in_(
                    [
                        "subscription.created",
                        "subscription.activated",
                        "subscription.renewed",
                        "subscription.cancelled",
                        "subscription.expired",
                    ]
                ),
                RawEvent.occurred_at <= cutoff,
            )
            .order_by(RawEvent.entity_id, RawEvent.occurred_at.asc())
        )
        return list((await self._session.scalars(stmt)).all())
