"""Task 16: fetches one location's Google performance data and replaces what is stored.

One attempt per call, never raises for a Google failure:

  * success    -> the whole window is replaced in one transaction, next run in about a day;
  * 429 / 5xx  -> nothing is deleted, next attempt after a growing delay or Google's Retry-After if that is longer;
  * 401        -> the token is refreshed once; a second 401 counts as a temporary failure;
  * 403 / 404  -> next attempt the next day, with the reason;
  * grant gone -> `RECONNECT_REQUIRED`; the worker continues as soon as the account is connected again.

After a failure the last good data stays until it expires. It is never replaced by zeros or by nothing.

Google is called without a database transaction open. Before saving, the account row is locked and read again: the data
is dropped if the account was disconnected, moved to another Sendlo user or deleted meanwhile, or if another worker took
over the claim. Disconnect, deletion and a change of owner delete the stored rows under the same lock, so data of a
previous owner can neither remain nor come back.

Only read calls are made. Logs carry counts and internal ids, no Google content.
"""

from __future__ import annotations

import random
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.enums import GmbPerformanceSyncStatus as Status
from app.models.gmb_account import GmbAccount
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_performance_repository import GmbPerformanceRepository, KeywordValue
from app.services.audit.collector import PERFORMANCE_METRICS, _months_back, _optional_api_failure
from app.services.audit.snapshot import _int_or_none, parse_date, parse_keywords
from app.services.google_client import (
    GoogleAuthExpiredError,
    GoogleBusinessProfileClient,
    GoogleOAuthGrantInvalidError,
    GooglePermissionDeniedError,
    GoogleRateLimitedError,
    GoogleResourceNotFoundError,
)
from app.services.location_service import _bare_location_resource
from app.services.oauth_service import GmbOAuthService
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.logging import get_logger
from sendlo_shared.utils import capped_exponential_backoff_seconds

logger = get_logger("gmb-service.performance_sync")

#: Requested on their own: not every business type has them, and production has never asked for them. If Google rejects
#: the request, the main figures are unaffected.
OPTIONAL_METRICS = ("BUSINESS_FOOD_MENU_CLICKS", "MESSAGING_CLICKS")
#: Google adds the months of a request together, so each month is its own request.
KEYWORD_MONTHS = 2


def parse_daily_values(raw: dict) -> dict[str, dict[date, int | None]]:
    """Like the audit's `parse_daily_metrics`, but a day Google returned without a value stays None, so what is stored
    is what Google said."""
    out: dict[str, dict[date, int | None]] = {}
    for multi in raw.get("multiDailyMetricTimeSeries") or []:
        for series in (multi or {}).get("dailyMetricTimeSeries") or []:
            metric = (series or {}).get("dailyMetric")
            if not metric:
                continue
            days = out.setdefault(str(metric), {})
            for point in (series.get("timeSeries") or {}).get("datedValues") or []:
                day = parse_date((point or {}).get("date"))
                if day is None:
                    continue
                value, known = _int_or_none(point.get("value")), days.get(day)
                # Google splits some metrics into sub-series for the same day.
                days[day] = value if known is None else known + (value or 0)
    return out


@dataclass
class _Fetched:
    daily: dict[str, dict[date, int | None]]
    requested: list[str]
    #: None: not due, or the request failed. Stored terms stay as they are.
    keywords: dict[date, list[KeywordValue]] | None = None


@dataclass
class PerformanceSyncResult:
    status: Status
    reason: str | None = None
    rows: int = 0
    keywords: int = 0
    #: False: nothing was recorded (the claim was lost, or the account changed meanwhile).
    saved: bool = True
    retry_after: float | None = None


class PerformanceSyncService:
    def __init__(
        self, *, session: AsyncSession, settings: Settings, google_client: GoogleBusinessProfileClient,
        oauth_service: GmbOAuthService,
    ) -> None:
        self._session = session
        self._settings = settings
        self._google = google_client
        self._oauth = oauth_service
        self._accounts = GmbAccountRepository(session)
        self._locations = GmbLocationRepository(session)
        self._performance = GmbPerformanceRepository(session)

    async def sync(self, location_id: uuid.UUID, *, claim_token: uuid.UUID) -> PerformanceSyncResult:
        now = datetime.now(timezone.utc)
        location = await self._locations.get_by_id(location_id, now=now)
        account = await self._accounts.get_by_id(location.gmb_account_id) if location is not None else None
        if (location is None or account is None or not location.enabled or not account.connected
                or location.google_location_resource is None):
            # Changed since it was claimed; it isn't selected again until that changes back.
            await self._performance.finish(location_id, claim_token=claim_token)
            await self._session.commit()
            return PerformanceSyncResult(Status.PENDING, "not_eligible", saved=False)
        account_id, owner_id = account.id, account.user_id
        bare = _bare_location_resource(location.google_location_resource)
        state = await self._performance.get_sync(location_id)
        failures = state.failures if state is not None else 0
        keywords_at = state.keywords_synced_at if state is not None else None
        keywords_due = keywords_at is None or (
            now - keywords_at >= timedelta(days=self._settings.gmb_performance_keyword_interval_days)
        )
        await self._session.commit()

        try:
            fetched = await self._fetch(account, bare, today=now.date(), keywords_due=keywords_due)
        except GoogleOAuthGrantInvalidError:
            result = PerformanceSyncResult(Status.RECONNECT_REQUIRED, "access_revoked")
        except (GooglePermissionDeniedError, GoogleResourceNotFoundError) as exc:
            result = PerformanceSyncResult(Status.BLOCKED, _optional_api_failure(exc)[1])
        except ExternalServiceException as exc:
            result = PerformanceSyncResult(Status.RETRYING, _optional_api_failure(exc)[1])
            if isinstance(exc, GoogleRateLimitedError):
                result.retry_after = exc.retry_after_seconds
        else:
            result = await self._save(location_id, account_id, owner_id, claim_token, fetched, now=now)
        if result.status is not Status.OK:
            await self._session.rollback()
            retrying = result.status is Status.RETRYING
            result.saved = await self._performance.finish(
                location_id, claim_token=claim_token, status=result.status.value, reason=result.reason,
                last_attempt_at=now, failures=failures + 1 if retrying else 0,
                next_run_at=now + (self._retry_delay(failures, result.retry_after) if retrying else self._regular_delay()),
            )
        await self._session.commit()
        (logger.info if result.status is Status.OK else logger.warning)("gmb_performance_sync.finished", extra={
            "gmb_location_id": str(location_id), "status": result.status.value, "reason": result.reason,
            "rows": result.rows, "keywords": result.keywords, "saved": result.saved,
        })
        return result

    def _retry_delay(self, failures: int, retry_after: float | None) -> timedelta:
        delay = capped_exponential_backoff_seconds(
            min(failures + 1, 20), base_seconds=self._settings.gmb_performance_retry_base_seconds,
            max_seconds=self._settings.gmb_performance_retry_max_seconds,
        )
        return timedelta(seconds=max(delay, retry_after or 0))

    def _regular_delay(self) -> timedelta:
        return timedelta(seconds=self._settings.gmb_performance_sync_interval_seconds
                         + random.uniform(0, self._settings.gmb_performance_sync_jitter_seconds))

    # ------------------------------------------------------------------------------------------------- Google
    async def _fetch(self, account: GmbAccount, bare: str, *, today: date, keywords_due: bool) -> _Fetched:
        refreshed = False
        token = await self._oauth.get_valid_access_token(account)
        await self._session.commit()  # a refresh locks the account row

        async def call(fn: Callable[[str], Awaitable[dict]]) -> dict:
            nonlocal token, refreshed
            try:
                return await fn(token) or {}
            except GoogleAuthExpiredError:
                if refreshed:
                    raise
                refreshed = True
                token = await self._oauth.force_refresh_access_token(account)
                await self._session.commit()
                return await fn(token) or {}

        end = today - timedelta(days=self._settings.gmb_performance_lag_days)
        start = end - timedelta(days=self._settings.gmb_performance_history_days - 1)

        async def daily(metrics: tuple[str, ...]) -> dict[str, dict[date, int | None]]:
            return parse_daily_values(await call(lambda t: self._google.fetch_daily_metrics(
                access_token=t, location_resource=bare, metrics=list(metrics), start=start, end=end)))

        fetched = _Fetched(daily=await daily(PERFORMANCE_METRICS), requested=list(PERFORMANCE_METRICS))
        try:
            fetched.daily |= await daily(OPTIONAL_METRICS)
            fetched.requested += OPTIONAL_METRICS
        except ExternalServiceException as exc:
            logger.warning("gmb_performance_sync.optional_metrics_failed", extra={"error_type": type(exc).__name__})
        if keywords_due:
            last = _months_back(end.replace(day=1), 1)
            try:
                fetched.keywords = {
                    month: await self._keywords(call, bare, month)
                    for month in [_months_back(last, n) for n in range(KEYWORD_MONTHS)]
                }
            except ExternalServiceException as exc:
                # Tried again with the next daily sync.
                logger.warning("gmb_performance_sync.keywords_failed", extra={"error_type": type(exc).__name__})
        return fetched

    async def _keywords(self, call, bare: str, month: date) -> list[KeywordValue]:
        pages, page_token = [], None
        for _ in range(self._settings.gmb_performance_keyword_max_pages):
            data = await call(lambda t, pt=page_token: self._google.list_search_keywords_monthly(
                access_token=t, location_resource=bare, start=month, end=month, page_token=pt))
            pages.append(data)
            page_token = data.get("nextPageToken")
            if not page_token:
                break
        else:
            logger.info("gmb_performance_sync.keywords_truncated", extra={"pages": len(pages)})
        return [KeywordValue(k.keyword, k.value, k.threshold) for k in parse_keywords(pages)]

    # --------------------------------------------------------------------------------------------------- save
    async def _save(
        self, location_id: uuid.UUID, account_id: uuid.UUID, owner_id: uuid.UUID, claim_token: uuid.UUID,
        fetched: _Fetched, *, now: datetime,
    ) -> PerformanceSyncResult:
        account = await self._accounts.get_locked_by_id(account_id)
        if account is None or not account.connected or account.user_id != owner_id:
            await self._performance.finish(location_id, claim_token=claim_token)
            return PerformanceSyncResult(Status.OK, "account_changed", saved=False)
        days = [day for values in fetched.daily.values() for day in values]
        values = {
            "status": Status.OK.value, "reason": None, "failures": 0, "last_attempt_at": now, "last_success_at": now,
            "data_through": max(days) if days else None, "next_run_at": now + self._regular_delay(),
        }
        if fetched.keywords is not None:
            values["keywords_synced_at"] = now
        if not await self._performance.finish(location_id, claim_token=claim_token, **values):
            return PerformanceSyncResult(Status.OK, "claim_lost", saved=False)
        expires_at = now + timedelta(days=self._settings.gmb_performance_retention_days)
        result = PerformanceSyncResult(Status.OK)
        result.rows = await self._performance.replace_daily(
            location_id, metrics=fetched.requested, values=fetched.daily, fetched_at=now, expires_at=expires_at)
        for month, terms in (fetched.keywords or {}).items():
            result.keywords += await self._performance.replace_keywords(
                location_id, month=month, keywords=terms, fetched_at=now, expires_at=expires_at)
        return result
