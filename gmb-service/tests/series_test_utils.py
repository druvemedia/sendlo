"""GMB-10G test support: build the series service graph, insert series/occurrence
rows directly (bypassing API validation, for worker/race tests), and a text
generator that produces DISTINCT bodies per call (so tests can assert content
isolation between occurrences). Reuses 10F's `seed_post`/`cleanup`/`schedule_settings`
where the shapes match (same location/account seeding).
"""

from __future__ import annotations

import itertools
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import delete, update

from app.core.config import Settings, get_settings
from app.models.business_context import GmbBusinessContext
from app.models.enums import GmbPostGenerationStatus
from app.models.gmb_account import GmbAccount
from app.models.gmb_location import GmbLocation
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.gmb_post_schedule import GmbPostSchedule
from app.models.gmb_post_series import GmbPostSeries, GmbPostSeriesOccurrence
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_post_series_repository import GmbPostSeriesRepository
from app.services.ai.post_input import GMBPostGenerationResult
from app.services.series_recurrence import local_today, resolve_occurrence
from app.workers.post_series_worker import build_series_service
from sendlo_shared.redis import RedisClient
from tests.image_test_utils import make_store
from tests.schedule_test_utils import BODY, schedule_settings

PUBLIC_BASE = "https://sendlo.one/gmb-post-images"

# GMB-11C: an AUTO series needs a real topic source (the primary category is
# never a topic), so seeded locations carry synced services by default. Pass
# `service_items=None` to seed a location with no services at all.
DEFAULT_SERVICE_ITEMS = [
    {"kind": "free_form", "category": "categories/gcid:hair_salon", "display_name": "Hair coloring"},
    {"kind": "free_form", "category": "categories/gcid:hair_salon", "display_name": "Keratin treatment"},
]
_DEFAULT = object()


@dataclass
class SeededLocation:
    owner_id: uuid.UUID
    account_id: uuid.UUID
    location_id: uuid.UUID
    location_resource: str


class DistinctTextGenerator:
    """Every call returns a DIFFERENT body (content isolation between occurrences).
    Deterministic (no randomness), never raises unless `fail_times` says so."""

    def __init__(self, *, fail_times: int = 0):
        self._n = itertools.count(1)
        self._fail_times = fail_times
        self.calls = 0

    async def generate(self, inputs):  # noqa: ARG002
        self.calls += 1
        if self.calls <= self._fail_times:
            raise RuntimeError("simulated generation failure")
        n = next(self._n)
        return GMBPostGenerationResult(
            title=f"Update #{n}", body=f"{BODY} (occurrence {n})", cta_text=None,
            provider="fake", model="fake-1", prompt_tokens=1, completion_tokens=1,
        )


async def seed_location(session, *, enabled: bool = True, connected: bool = True,
                        location_expires_in: timedelta | None = timedelta(days=30),
                        service_items=_DEFAULT) -> SeededLocation:
    owner_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    accounts, locations = GmbAccountRepository(session), GmbLocationRepository(session)
    account = await accounts.upsert_by_google_user_id(
        user_id=owner_id, google_user_id=f"google-{uuid.uuid4().hex[:10]}", access_token="fake-token",
        refresh_token="fake-refresh", token_expires_at=None, scope=None, email=None,
    )
    account.connected = connected
    resource = f"accounts/1/locations/{uuid.uuid4().hex[:10]}"
    location = await locations.upsert(
        gmb_account_id=account.id, google_account_resource="accounts/1", google_location_resource=resource,
        display_name="Series Location", address=None, is_verified=True, synced_at=now,
        content_expires_at=(now + location_expires_in) if location_expires_in is not None else None,
    )
    await locations.set_enabled(location, enabled=enabled)
    location.service_items = list(DEFAULT_SERVICE_ITEMS) if service_items is _DEFAULT else service_items
    await session.flush()
    return SeededLocation(owner_id, account.id, location.id, resource)


def series_settings(**overrides) -> Settings:
    return schedule_settings(**overrides)


def start_date_in(time_zone: str, *, now: datetime | None = None) -> date:
    """A `start_date` that is valid for a series in `time_zone` whatever the clock.

    The service rejects a start date before TODAY IN THE SERIES TIMEZONE, taken
    from the DATABASE clock (`local_today(await db_now(), zone)` in `create`), so a
    test must not use the runner's `date.today()` for a non-UTC series: for
    Asia/Kolkata that date is "yesterday" every day from 18:30 to 24:00 UTC.
    Tomorrow in the zone is always valid — even if the test crosses the zone's
    midnight, or the runner's clock (the default `now`) differs from the database's
    by less than a day. Pass the database's `now` where a session is at hand."""
    now = now or datetime.now(timezone.utc)
    return local_today(now, time_zone) + timedelta(days=1)


async def graph(session, *, generator=None, store=None, settings=None, redis=None, image_service_factory=None):
    redis = redis or RedisClient(get_settings().redis_url)
    return await build_series_service(
        session, settings or series_settings(), generator=generator, store=store, redis=redis,
        image_service_factory=image_service_factory,
    )


async def insert_series(session, loc: SeededLocation, **fields) -> GmbPostSeries:
    defaults = dict(
        gmb_location_id=loc.location_id, created_by_user_id=loc.owner_id,
        frequency_unit="DAY", interval_count=1, weekdays=None, local_time="09:00", time_zone="UTC",
        start_date=date.today(), end_date=None, max_occurrences=None,
        topic_mode="AUTO", topic=None, details=None, cta_text=None, cta_action_type=None, cta_url=None,
    )
    defaults.update(fields)
    return await GmbPostSeriesRepository(session).insert_series(**defaults)


async def insert_occurrence(session, series: GmbPostSeries, occurrence_date: date, **fields) -> GmbPostSeriesOccurrence:
    r = resolve_occurrence(series.local_time, series.time_zone, occurrence_date)
    defaults = dict(
        id=uuid.uuid4(), series_id=series.id, gmb_location_id=series.gmb_location_id,
        occurrence_date=occurrence_date, scheduled_local=r.local, scheduled_for=r.instant_utc,
        time_zone=series.time_zone, dst_adjusted=r.dst_adjusted, status="PENDING_GENERATION",
        pattern_version=series.pattern_version, generation_attempts=0,
    )
    defaults.update(fields)
    row = GmbPostSeriesOccurrence(**defaults)
    session.add(row)
    await session.flush()
    return row


async def make_due(session, occ_id, *, minutes_ago: float = 1) -> None:
    when = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    await session.execute(update(GmbPostSeriesOccurrence).where(GmbPostSeriesOccurrence.id == occ_id).values(scheduled_for=when))
    await session.flush()


async def cleanup(session, *locs: SeededLocation) -> None:
    for loc in locs:
        # Occurrences reference both series and posts/schedules — delete them FIRST,
        # then the series, then everything else (same FK-safe order as `_cancel_future`
        # deleting live data never has to worry about, since it only ever UPDATEs).
        await session.execute(delete(GmbPostSeriesOccurrence).where(GmbPostSeriesOccurrence.gmb_location_id == loc.location_id))
        await session.execute(delete(GmbPostSeries).where(GmbPostSeries.gmb_location_id == loc.location_id))
        await session.execute(delete(GmbPostSchedule).where(GmbPostSchedule.gmb_location_id == loc.location_id))
        await session.execute(delete(GmbPostGenerationAttempt).where(GmbPostGenerationAttempt.gmb_location_id == loc.location_id))
        await session.execute(delete(GmbBusinessContext).where(GmbBusinessContext.gmb_location_id == loc.location_id))
        await session.execute(delete(GmbLocation).where(GmbLocation.id == loc.location_id))
        await session.execute(delete(GmbAccount).where(GmbAccount.id == loc.account_id))
