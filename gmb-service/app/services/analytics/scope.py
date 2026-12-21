"""Task 16: whose locations a request is about, and how fresh their Google data is.

Tenant isolation lives here: locations are always resolved from the signed-in user through `gmb_accounts.user_id`. A
client can only narrow that set to one of its own locations; an unknown and a foreign id both answer 404.
"""

from __future__ import annotations

import uuid
import zoneinfo
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.business_context import GmbBusinessContext
from app.models.enums import GmbPerformanceSyncStatus, ReviewSyncStatus
from app.models.gmb_account import GmbAccount
from app.models.gmb_location import GmbLocation
from app.models.gmb_performance import GmbPerformanceSync
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_performance_repository import GmbPerformanceRepository
from sendlo_shared.comparison import MetricState
from sendlo_shared.exceptions import NotFoundException

#: Used when the owner hasn't told us the location's time zone (`gmb_business_context.time_zone`).
DEFAULT_TIME_ZONE = "Asia/Kolkata"
#: A sync is about daily. Older than this, the figures are shown with a warning.
STALE_AFTER = timedelta(hours=48)


@dataclass
class LocationScope:
    id: uuid.UUID
    account_id: uuid.UUID
    name: str | None
    address: str | None
    zone: ZoneInfo
    time_zone_is_default: bool
    connected: bool
    #: Google's figures: are there any to show, and if not, why.
    performance_state: MetricState
    performance_reason: str | None
    data_through: date | None
    synced_at: datetime | None
    stale: bool
    #: First and last stored day and whether there is any value, per Google metric.
    history: dict[str, tuple[date, date, bool]]
    reviews_state: MetricState
    reviews_synced_at: datetime | None
    review_total: int | None
    review_average: float | None
    #: The latest sync read every review Google has, so what it didn't see no longer exists there.
    reviews_complete: bool

    @property
    def has_performance(self) -> bool:
        return bool(self.history)


@dataclass
class AnalyticsScope:
    locations: list[LocationScope]
    accounts_total: int
    accounts_connected: int
    #: Locations found at Google that the owner hasn't turned on in Sendlo.
    disabled_locations: int

    @property
    def zone(self) -> ZoneInfo:
        """The zone "today" is taken in: the one most locations share."""
        if not self.locations:
            return ZoneInfo(DEFAULT_TIME_ZONE)
        return ZoneInfo(Counter(item.zone.key for item in self.locations).most_common(1)[0][0])


class AnalyticsScopeLoader:
    def __init__(self, session: AsyncSession, settings: Settings) -> None:
        self._session = session
        self._settings = settings
        self._performance = GmbPerformanceRepository(session)

    async def load(self, *, user_id: uuid.UUID, now: datetime, location_id: uuid.UUID | None = None) -> AnalyticsScope:
        if location_id is not None:
            owned = await GmbLocationRepository(self._session).get_owned_by_user(
                location_id=location_id, user_id=user_id, now=now)
            if owned is None or not owned.enabled:
                raise NotFoundException("Location not found")
        stmt = (
            select(GmbLocation, GmbAccount.connected, GmbBusinessContext.time_zone)
            .join(GmbAccount, GmbAccount.id == GmbLocation.gmb_account_id)
            .outerjoin(GmbBusinessContext, GmbBusinessContext.gmb_location_id == GmbLocation.id)
            .where(GmbAccount.user_id == user_id, GmbLocation.enabled.is_(True))
            .order_by(GmbLocation.created_at, GmbLocation.id)
        )
        if location_id is not None:
            stmt = stmt.where(GmbLocation.id == location_id)
        rows = (await self._session.execute(stmt)).all()
        ids = [location.id for location, _, _ in rows]
        states = await self._performance.sync_states(ids)
        history: dict[uuid.UUID, dict[str, tuple[date, date, bool]]] = {}
        if self._settings.gmb_analytics_enabled:  # off: stored figures, if any, aren't shown either
            for (item_id, metric), span in (await self._performance.history(ids, now=now)).items():
                history.setdefault(item_id, {})[metric] = span
        accounts = (await self._session.execute(
            select(func.count(), func.count().filter(GmbAccount.connected.is_(True))).where(GmbAccount.user_id == user_id)
        )).one()
        disabled = await self._session.scalar(
            select(func.count()).select_from(GmbLocation).join(GmbAccount, GmbAccount.id == GmbLocation.gmb_account_id)
            .where(GmbAccount.user_id == user_id, GmbAccount.connected.is_(True), GmbLocation.enabled.is_(False),
                   GmbLocation.google_location_resource.is_not(None))
        )
        return AnalyticsScope(
            locations=[self._location(location, bool(connected), time_zone, states.get(location.id),
                                      history.get(location.id, {}), now)
                       for location, connected, time_zone in rows],
            accounts_total=accounts[0], accounts_connected=accounts[1], disabled_locations=int(disabled or 0),
        )

    def _location(
        self, location: GmbLocation, connected: bool, time_zone: str | None, sync: GmbPerformanceSync | None,
        history: dict[str, tuple[date, date, bool]], now: datetime,
    ) -> LocationScope:
        # Not cleared here: a read must not write. Expired content is left out instead.
        expired = location.google_content_expires_at is not None and location.google_content_expires_at <= now
        totals_expired = expired or location.google_review_totals_at is None or (
            location.google_review_totals_at <= now - timedelta(days=self._settings.gmb_performance_retention_days))
        total = None if totals_expired else location.google_review_total
        state, reason = self._performance_state(location, connected, sync, bool(history), expired)
        reviews_state: MetricState = "ok"
        if location.last_review_sync_at is None:
            reviews_state = "not_synced_yet" if connected else "reconnect_required"
        zone, is_default = _zone(time_zone)
        cap = self._settings.gmb_review_sync_max_pages * self._settings.gmb_review_sync_page_size
        return LocationScope(
            id=location.id, account_id=location.gmb_account_id, name=None if expired else location.display_name,
            address=None if expired else location.address, zone=zone, time_zone_is_default=is_default,
            connected=connected, performance_state=state, performance_reason=reason,
            data_through=max((last for _, last, _ in history.values()), default=None),
            synced_at=sync.last_success_at if sync is not None and history else None,
            stale=bool(history) and (sync is None or sync.last_success_at is None
                                     or now - sync.last_success_at > STALE_AFTER),
            history=history, reviews_state=reviews_state, reviews_synced_at=location.last_review_sync_at,
            review_total=total, review_average=None if totals_expired else location.google_review_average,
            reviews_complete=(location.review_sync_status is ReviewSyncStatus.OK and total is not None and total <= cap),
        )

    def _performance_state(
        self, location: GmbLocation, connected: bool, sync: GmbPerformanceSync | None, has_data: bool, expired: bool
    ) -> tuple[MetricState, str | None]:
        if not self._settings.gmb_analytics_enabled:
            return "unavailable", "feature_disabled"
        reason = sync.reason if sync is not None else None
        if has_data:
            return "ok", reason if connected else "access_revoked"
        if not connected:
            return "reconnect_required", "access_revoked"
        if location.google_location_resource is None or expired:
            return "unavailable", "location_needs_reselect"
        if sync is not None and sync.status == GmbPerformanceSyncStatus.BLOCKED.value:
            return "unavailable", reason
        if sync is not None and sync.status == GmbPerformanceSyncStatus.OK.value:
            # Google answered, but with no day at all: a new or barely used profile.
            return "not_reported", "no_data_at_google"
        return "not_synced_yet", reason


def _zone(name: str | None) -> tuple[ZoneInfo, bool]:
    try:
        if name:
            return ZoneInfo(name), False
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        pass
    return ZoneInfo(DEFAULT_TIME_ZONE), True
