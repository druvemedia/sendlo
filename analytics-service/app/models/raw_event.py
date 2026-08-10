"""The `analytics.raw_events` table: an immutable, append-only log of every
domain event this service has ingested from RabbitMQ (plus client-side
product events accepted via `POST /api/v1/analytics/events`).

Immutable by convention (Analytics Platform, Phase 0 audit + Phase 1
review): once a row is written, nothing here updates `properties`,
reinterprets `occurred_at`, or overwrites a historical row — a schema
change to a *future* event is expressed as a new `event_version`, not by
rewriting old rows. Nothing in this service's code path currently issues an
`UPDATE` against this table; the only mutations are `INSERT`.

`event_id` carries the *idempotency* guarantee: `EventConsumer` already
does a Redis-backed pre-check, but the real, durable guarantee is this
column's unique constraint — `INSERT ... ON CONFLICT (event_id) DO NOTHING`
(see `RawEventRepository.record`) makes a redelivered message a no-op even
if the Redis pre-check was ever bypassed or its key expired.

`workspace_id`/`actor_id`/`channel_account_id`/`entity_id` are `String`,
not a native UUID column: several source events carry Meta-assigned string
ids (Instagram comment/media/message ids) that are not UUIDs at all, and
every one of these fields already arrives as a plain string on the typed
event payload (see `sendlo_shared.event_bus.events`) — storing them as
opaque strings here avoids a lossy cast either direction.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Index, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import UUIDPrimaryKeyMixin


class RawEvent(Base, UUIDPrimaryKeyMixin):
    __tablename__ = "raw_events"

    # The *source* event's own id (see `BaseEvent.event_id`) — this is what
    # `event_id` means here, not a synonym for this row's own primary key.
    event_id: Mapped[str] = mapped_column(String(64), nullable=False)
    event_name: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    event_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")

    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ingested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    actor_type: Mapped[str] = mapped_column(String(20), nullable=False, default="SYSTEM", server_default="SYSTEM")
    actor_id: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # = user_id today — no Workspace entity exists anywhere in this
    # platform (Phase 0 audit, confirmed again against the Feature 3
    # precedent). Nullable for events with no resolvable owner (e.g. a raw
    # `comment.received` before it's matched to an automation/workspace).
    workspace_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)

    product: Mapped[str] = mapped_column(String(50), nullable=False, default="sendlo", server_default="sendlo")
    product_area: Mapped[str] = mapped_column(String(50), nullable=False, index=True)

    # `channel` as a plain column (not a per-channel table) is what lets
    # "instagram today, whatsapp later, combined total" all read from the
    # same table — see the approved plan's Phase 3 data model.
    channel: Mapped[str | None] = mapped_column(String(50), nullable=True)
    channel_account_id: Mapped[str | None] = mapped_column(String(255), nullable=True)

    source: Mapped[str] = mapped_column(String(50), nullable=False)

    entity_type: Mapped[str | None] = mapped_column(String(50), nullable=True)
    entity_id: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Full event payload, verbatim — the columns above exist purely so
    # common aggregation queries don't need to unpack JSON on every read
    # (same "extracted columns over the source-of-truth payload" pattern as
    # webhook-service's `Event.payload`), `properties` stays authoritative.
    properties: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    event_metadata: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")

    __table_args__ = (
        UniqueConstraint("event_id", name="uq_raw_events_event_id"),
        Index("ix_raw_events_occurred_at", "occurred_at"),
        Index("ix_raw_events_workspace_id_occurred_at", "workspace_id", "occurred_at"),
        Index("ix_raw_events_event_name_occurred_at", "event_name", "occurred_at"),
        Index("ix_raw_events_product_area_occurred_at", "product_area", "occurred_at"),
    )
