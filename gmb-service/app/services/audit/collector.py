"""GMB-AUDIT-1: fresh, READ-ONLY Google collection for one audit.

Every source is fetched live (never the stored sync rows — an audit must work
for a location Sendlo has never synced, e.g. a marketer's client) and fails
independently: one failing source becomes a FAILED/UNAVAILABLE `SourceResult`
and the audit carries on. Nothing collected here is written to the sync tables;
it lives in memory until the engine turns it into findings.

Only read calls are made (`google_client` methods named in
`_AUDIT_GOOGLE_METHODS`, boundary-tested). A 401 triggers exactly one forced
token refresh for the whole run (same pattern as profile/review sync).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta, timezone

from app.models.gmb_account import GmbAccount
from app.models.gmb_location import GmbLocation
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_owner_service_repository import GmbOwnerServiceRepository
from app.services.audit.snapshot import (
    AuditSnapshot,
    Media,
    Performance,
    Posts,
    Reviews,
    SendloConfig,
    Source,
    SourceResult,
    SourceState,
    parse_attributes,
    parse_catalog,
    parse_daily_metrics,
    parse_google_updated,
    parse_keywords,
    parse_media_item,
    parse_post,
    parse_profile,
    parse_review,
)
from app.services.google_client import (
    GoogleAuthExpiredError,
    GoogleBusinessProfileClient,
    GooglePermissionDeniedError,
    GoogleRateLimitedError,
    GoogleResourceNotFoundError,
)
from app.services.location_service import _bare_location_resource, _category_ids
from app.services.oauth_service import GmbOAuthService
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.audit_collector")

#: The only Google client methods the audit may call — all read-only.
_AUDIT_GOOGLE_METHODS = (
    "get_location_for_audit",
    "get_categories",
    "get_google_updated",
    "get_location_attributes",
    "list_available_attributes",
    "list_reviews_page",
    "list_local_posts_for_audit",
    "list_media_page",
    "get_customer_media_count",
    "fetch_daily_metrics",
    "list_search_keywords_monthly",
)

PERFORMANCE_METRICS = (
    "BUSINESS_IMPRESSIONS_DESKTOP_MAPS",
    "BUSINESS_IMPRESSIONS_DESKTOP_SEARCH",
    "BUSINESS_IMPRESSIONS_MOBILE_MAPS",
    "BUSINESS_IMPRESSIONS_MOBILE_SEARCH",
    "CALL_CLICKS",
    "BUSINESS_DIRECTION_REQUESTS",
    "WEBSITE_CLICKS",
    "BUSINESS_BOOKINGS",
)
# Performance data lags a few days; history is requested far enough back for a
# year-over-year comparison of the latest 28 days.
_PERFORMANCE_LAG_DAYS = 3
_PERFORMANCE_HISTORY_DAYS = 400


def _classify(exc: Exception) -> tuple[SourceState, str]:
    if isinstance(exc, GooglePermissionDeniedError):
        return SourceState.FAILED, "permission_denied"
    if isinstance(exc, GoogleResourceNotFoundError):
        return SourceState.FAILED, "not_found"
    if isinstance(exc, GoogleRateLimitedError):
        return SourceState.FAILED, "rate_limited"
    if isinstance(exc, GoogleAuthExpiredError):
        return SourceState.FAILED, "auth_expired"
    return SourceState.FAILED, "google_error"


class AuditCollector:
    def __init__(
        self,
        *,
        settings,
        google_client: GoogleBusinessProfileClient,
        oauth_service: GmbOAuthService,
        context_repo: BusinessContextRepository,
        owner_service_repo: GmbOwnerServiceRepository,
    ) -> None:
        self._settings = settings
        self._google = google_client
        self._oauth = oauth_service
        self._contexts = context_repo
        self._owner_services = owner_service_repo
        self._account: GmbAccount | None = None
        self._token: str | None = None
        self._refreshed = False

    async def _call(self, fn: Callable[[str], Awaitable]):
        """Runs one Google read with the current token; on a 401, refreshes the
        token ONCE for the whole run and retries this call."""
        try:
            return await fn(self._token)
        except GoogleAuthExpiredError:
            if self._refreshed:
                raise
            self._refreshed = True
            self._token = await self._oauth.force_refresh_access_token(self._account)
            return await fn(self._token)

    async def collect(self, *, location: GmbLocation, account: GmbAccount) -> AuditSnapshot:
        now = datetime.now(timezone.utc)
        self._account = account
        self._token = await self._oauth.get_valid_access_token(account)
        sources: dict[Source, SourceResult] = {}
        snap = AuditSnapshot(as_of=now, sources=sources)
        qualified = location.google_location_resource
        bare = _bare_location_resource(qualified)

        # --- PROFILE + CATEGORIES ----------------------------------------
        raw_profile = None
        try:
            raw_profile = await self._call(lambda t: self._google.get_location_for_audit(access_token=t, location_resource=bare))
            sources[Source.PROFILE] = SourceResult(SourceState.OK, fetched_at=_now())
        except ExternalServiceException as exc:
            sources[Source.PROFILE] = SourceResult(*_classify(exc))
            logger.warning("gmb_audit.source_failed", extra={"source": "PROFILE", "error_type": type(exc).__name__})

        service_type_names: dict[str, str] = {}
        if raw_profile is not None:
            category_ids = _category_ids(raw_profile.get("categories"))
            try:
                cats = await self._call(lambda t: self._google.get_categories(access_token=t, category_names=category_ids))
                snap.catalog = parse_catalog(cats)
                service_type_names = snap.catalog.service_types
                sources[Source.CATEGORIES] = SourceResult(SourceState.OK, fetched_at=_now())
            except ExternalServiceException as exc:
                sources[Source.CATEGORIES] = SourceResult(*_classify(exc))
            snap.profile = parse_profile(raw_profile, service_type_names=service_type_names)
        else:
            sources[Source.CATEGORIES] = SourceResult(SourceState.SKIPPED, "profile_unavailable")

        # --- GOOGLE UPDATES ------------------------------------------------
        await self._source(
            sources, Source.GOOGLE_UPDATED,
            lambda: self._call(lambda t: self._google.get_google_updated(access_token=t, location_resource=bare)),
            lambda raw: setattr(snap, "google_updated", parse_google_updated(raw or {})),
        )

        # --- ATTRIBUTES ----------------------------------------------------
        async def _attributes():
            set_raw = await self._call(lambda t: self._google.get_location_attributes(access_token=t, location_resource=bare))
            available = await self._call(lambda t: self._google.list_available_attributes(access_token=t, location_resource=bare))
            return parse_attributes(set_raw or {}, available or [])

        await self._source(sources, Source.ATTRIBUTES, _attributes, lambda v: setattr(snap, "attributes", v))

        # --- REVIEWS -------------------------------------------------------
        await self._source(sources, Source.REVIEWS, lambda: self._reviews(qualified), lambda v: setattr(snap, "reviews", v),
                           truncated=lambda v: v.truncated)

        # --- LOCAL POSTS ---------------------------------------------------
        await self._source(sources, Source.LOCAL_POSTS, lambda: self._posts(qualified), lambda v: setattr(snap, "posts", v),
                           truncated=lambda v: v.truncated)

        # --- MEDIA ---------------------------------------------------------
        await self._source(sources, Source.MEDIA, lambda: self._media(qualified), lambda v: setattr(snap, "media", v),
                           truncated=lambda v: v.truncated)

        # --- PERFORMANCE ---------------------------------------------------
        if not self._settings.gmb_audit_performance_enabled:
            sources[Source.PERFORMANCE] = SourceResult(SourceState.UNAVAILABLE, "performance_api_not_enabled")
        else:
            try:
                snap.performance = await self._performance(bare, today=now.date())
                sources[Source.PERFORMANCE] = SourceResult(SourceState.OK, fetched_at=_now())
            except GooglePermissionDeniedError:
                # 403 here almost always means the Performance API is not
                # enabled for the project (or the role cannot read it).
                sources[Source.PERFORMANCE] = SourceResult(SourceState.UNAVAILABLE, "performance_permission_denied")
            except ExternalServiceException as exc:
                sources[Source.PERFORMANCE] = SourceResult(*_classify(exc))

        # --- SENDLO CONFIGURATION (optional enrichment, never Google) -------
        snap.sendlo = await self._sendlo_config(location, account)
        sources[Source.SENDLO_CONFIG] = SourceResult(SourceState.OK, fetched_at=_now())
        return snap

    async def _source(self, sources, source: Source, fetch, store, *, truncated=None) -> None:
        try:
            value = await fetch()
        except ExternalServiceException as exc:
            sources[source] = SourceResult(*_classify(exc))
            logger.warning("gmb_audit.source_failed", extra={"source": source.value, "error_type": type(exc).__name__})
            return
        store(value)
        state = SourceState.TRUNCATED if truncated is not None and truncated(value) else SourceState.OK
        sources[source] = SourceResult(state, "page_cap_reached" if state is SourceState.TRUNCATED else None, fetched_at=_now())

    async def _reviews(self, qualified: str) -> Reviews:
        reviews = Reviews()
        page_token = None
        for page in range(self._settings.gmb_audit_review_max_pages):
            data = await self._call(
                lambda t, pt=page_token: self._google.list_reviews_page(
                    access_token=t, location_resource=qualified, page_token=pt, page_size=50
                )
            )
            if page == 0:
                total = data.get("totalReviewCount")
                reviews.total_count = int(total) if total is not None else 0
                avg = data.get("averageRating")
                reviews.average_rating = float(avg) if avg is not None else None
            reviews.items.extend(parse_review(r) for r in data.get("reviews") or [] if isinstance(r, dict))
            page_token = data.get("nextPageToken")
            if not page_token:
                break
        else:
            reviews.truncated = bool(page_token)
        return reviews

    async def _posts(self, qualified: str) -> Posts:
        posts = Posts()
        page_token = None
        for _ in range(self._settings.gmb_audit_post_max_pages):
            items, page_token = await self._call(
                lambda t, pt=page_token: self._google.list_local_posts_for_audit(
                    access_token=t, location_resource=qualified, page_size=100, page_token=pt
                )
            )
            posts.items.extend(parse_post(p) for p in items)
            if not page_token:
                break
        else:
            posts.truncated = bool(page_token)
        return posts

    async def _media(self, qualified: str) -> Media:
        media = Media()
        page_token = None
        for page in range(self._settings.gmb_audit_media_max_pages):
            data = await self._call(
                lambda t, pt=page_token: self._google.list_media_page(
                    access_token=t, location_resource=qualified, page_size=100, page_token=pt
                )
            )
            if page == 0:
                total = data.get("totalMediaItemCount")
                media.owner_total = int(total) if total is not None else 0
            media.items.extend(parse_media_item(m) for m in data.get("mediaItems") or [] if isinstance(m, dict))
            page_token = data.get("nextPageToken")
            if not page_token:
                break
        else:
            media.truncated = bool(page_token)
        if media.owner_total is not None and media.owner_total < len(media.items):
            media.owner_total = len(media.items)
        try:
            media.customer_total = await self._call(
                lambda t: self._google.get_customer_media_count(access_token=t, location_resource=qualified)
            )
        except ExternalServiceException:
            media.customer_total = None  # customer count is optional; owner media still counts
        return media

    async def _performance(self, bare: str, *, today: date) -> Performance:
        end = today - timedelta(days=_PERFORMANCE_LAG_DAYS)
        start = end - timedelta(days=_PERFORMANCE_HISTORY_DAYS - 1)
        raw = await self._call(
            lambda t: self._google.fetch_daily_metrics(
                access_token=t, location_resource=bare, metrics=list(PERFORMANCE_METRICS), start=start, end=end
            )
        )
        perf = Performance(daily=parse_daily_metrics(raw or {}), start=start, end=end)
        # Last three complete months of search keywords (monthly granularity).
        first_of_month = end.replace(day=1)
        kw_end = first_of_month - timedelta(days=1)
        kw_start = (kw_end.replace(day=1) - timedelta(days=60)).replace(day=1)
        pages = []
        page_token = None
        for _ in range(3):
            data = await self._call(
                lambda t, pt=page_token: self._google.list_search_keywords_monthly(
                    access_token=t, location_resource=bare, start=kw_start, end=kw_end, page_token=pt
                )
            )
            pages.append(data or {})
            page_token = (data or {}).get("nextPageToken")
            if not page_token:
                break
        perf.keywords = parse_keywords(pages)
        return perf

    async def _sendlo_config(self, location: GmbLocation, account: GmbAccount) -> SendloConfig:
        context = await self._contexts.get_by_location_id(location.id)
        owner = await self._owner_services.list_for_location(location.id)
        return SendloConfig(
            business_name=getattr(context, "business_name", None),
            category=getattr(context, "category", None),
            language=getattr(context, "language", None),
            owner_services=[s.name for s in owner if getattr(s, "active", True)],
            has_logo=bool(getattr(context, "logo_object_key", None)),
            account_scope=account.scope,
            location_enabled=bool(location.enabled),
            review_sync_status=getattr(location.review_sync_status, "value", location.review_sync_status),
            profile_sync_status=getattr(location.profile_sync_status, "value", location.profile_sync_status),
        )


def _now() -> datetime:
    return datetime.now(timezone.utc)
