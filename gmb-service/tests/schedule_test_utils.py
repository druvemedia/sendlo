"""GMB-10F test support: seed an APPROVED post (and its location/account/image)
directly through the repositories, build the same service graph the worker uses,
and helpers for committed-data (race / worker) tests. No network: Google is the
fake client, object storage is `FakeMinio`, Redis is the real local instance.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, update

from app.core.config import Settings
from app.models.business_context import GmbBusinessContext
from app.models.enums import GmbPostGenerationStatus, GmbPostType
from app.models.gmb_account import GmbAccount
from app.models.gmb_location import GmbLocation
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.gmb_post_schedule import GmbPostSchedule
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.workers.post_schedule_worker import build_schedule_service
from tests.image_test_utils import make_image, make_store, settings_with
from tests.outbox_test_utils import delete_outbox_for_location

PUBLIC_BASE = "https://sendlo.one/gmb-post-images"
JPEG = make_image(1200, 800)  # noisy, well above Google's 10,240-byte floor
BODY = "Thank you for visiting us this week!"


def schedule_settings(**overrides) -> Settings:
    return settings_with(gmb_post_image_public_base_url=PUBLIC_BASE, **overrides)


@dataclass
class Seeded:
    owner_id: uuid.UUID
    account_id: uuid.UUID
    location_id: uuid.UUID
    post_id: uuid.UUID
    location_resource: str


async def seed_post(
    session,
    *,
    store=None,
    with_image: bool = False,
    image_age_days: float = 0,
    location_expires_in: timedelta | None = timedelta(days=30),
    enabled: bool = True,
    connected: bool = True,
    workflow_status: str = "APPROVED",
    post_type: GmbPostType = GmbPostType.UPDATE,
    owner_id: uuid.UUID | None = None,
    location_id: uuid.UUID | None = None,
) -> Seeded:
    """An approved Update post at a fresh enabled/connected location (or at an
    existing `location_id`), flushed but not necessarily committed."""
    owner_id = owner_id or uuid.uuid4()
    now = datetime.now(timezone.utc)
    accounts, locations = GmbAccountRepository(session), GmbLocationRepository(session)
    if location_id is None:
        account = await accounts.upsert_by_google_user_id(
            user_id=owner_id,
            google_user_id=f"google-{uuid.uuid4().hex[:10]}",
            access_token="fake-token",
            refresh_token="fake-refresh",
            token_expires_at=None,
            scope=None,
            email=None,
        )
        account.connected = connected
        resource = f"accounts/1/locations/{uuid.uuid4().hex[:10]}"
        location = await locations.upsert(
            gmb_account_id=account.id,
            google_account_resource="accounts/1",
            google_location_resource=resource,
            display_name="Sched Location",
            address=None,
            is_verified=True,
            synced_at=now,
            content_expires_at=(now + location_expires_in) if location_expires_in is not None else None,
        )
        await locations.set_enabled(location, enabled=enabled)
        account_id, location_id, location_resource = account.id, location.id, resource
    else:
        location = await locations.get_by_id(location_id)
        account_id, location_resource = location.gmb_account_id, location.google_location_resource

    post = GmbPostGenerationAttempt(
        id=uuid.uuid4(),
        gmb_location_id=location_id,
        post_type=post_type,
        status=GmbPostGenerationStatus.SUCCEEDED,
        title="Weekly update",
        body=BODY,
        body_char_count=len(BODY),
        cta_text=None,
        workflow_status=workflow_status,
        succeeded_at=now,
    )
    if workflow_status in ("APPROVED", "PUBLISHED", "PUBLISH_FAILED", "PUBLISH_UNKNOWN"):
        post.approved_title, post.approved_body, post.approved_at = "Weekly update", BODY, now
    session.add(post)
    await session.flush()
    if with_image:
        assert store is not None
        key = store.key_for(post.id)
        await store.upload_thumbnail(key=key, data=JPEG)
        post.image_status = "SUCCEEDED"
        post.image_object_key = key
        post.image_content_type = "image/jpeg"
        post.image_width, post.image_height, post.image_size_bytes = 1200, 800, len(JPEG)
        post.image_generated_at = now - timedelta(days=image_age_days)
    await session.flush()
    return Seeded(owner_id, account_id, location_id, post.id, location_resource)


def graph(session, *, client=None, store=None, settings=None, redis=None):
    """The exact service graph the worker builds (schedule + publishing)."""
    from app.core.config import get_settings
    from sendlo_shared.redis import RedisClient
    from tests.fake_google_client import FakeGoogleBusinessProfileClient

    # A fresh Redis client per graph: pytest-asyncio gives each test its own loop,
    # so the module-level singleton pool must not be reused across tests.
    redis = redis or RedisClient(get_settings().redis_url)
    return build_schedule_service(
        session,
        settings or schedule_settings(),
        store=store,
        google=client or FakeGoogleBusinessProfileClient(),
        redis=redis,
    )


def local_in(hours: float = 2, *, tz: str = "UTC") -> str:
    """A LOCAL wall-time string `hours` ahead of now in `tz`."""
    import zoneinfo

    when = datetime.now(timezone.utc) + timedelta(hours=hours)
    return when.astimezone(zoneinfo.ZoneInfo(tz)).strftime("%Y-%m-%dT%H:%M")


async def make_due(session, schedule_id, *, minutes_ago: float = 1) -> None:
    """Moves a schedule's due time into the (DB-clock) past — the test seam for
    "the time arrived", since the API refuses past times."""
    when = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    await session.execute(update(GmbPostSchedule).where(GmbPostSchedule.id == schedule_id).values(scheduled_for=when))
    await session.flush()


async def insert_schedule(session, seeded: Seeded, *, minutes_ago: float = 1, status: str = "SCHEDULED", **extra):
    """Directly inserts a schedule row (bypassing API validation) — for worker
    and race tests that need arbitrary due times/states."""
    from app.repositories.gmb_post_schedule_repository import GmbPostScheduleRepository

    row = await GmbPostScheduleRepository(session).insert(
        post_id=seeded.post_id,
        gmb_location_id=seeded.location_id,
        created_by_user_id=seeded.owner_id,
        scheduled_for=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago),
        time_zone=extra.pop("time_zone", "UTC"),
        scheduled_for_local=extra.pop("scheduled_for_local", "2026-01-01T00:00"),
        expects_image=extra.pop("expects_image", False),
        image_object_key=extra.pop("image_object_key", None),
    )
    if status != "SCHEDULED" or extra:
        await session.execute(update(GmbPostSchedule).where(GmbPostSchedule.id == row.id).values(status=status, **extra))
    await session.flush()
    return row


async def cleanup(session, *seeded: Seeded) -> None:
    for s in seeded:
        await delete_outbox_for_location(session, s.location_id)  # schedule outcomes (Unified Notifications Phase 1)
        await session.execute(delete(GmbPostSchedule).where(GmbPostSchedule.gmb_location_id == s.location_id))
        await session.execute(delete(GmbPostGenerationAttempt).where(GmbPostGenerationAttempt.gmb_location_id == s.location_id))
        await session.execute(delete(GmbBusinessContext).where(GmbBusinessContext.gmb_location_id == s.location_id))
        await session.execute(delete(GmbLocation).where(GmbLocation.id == s.location_id))
        await session.execute(delete(GmbAccount).where(GmbAccount.id == s.account_id))
