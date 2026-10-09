"""GMB-AUDIT-1 collector: fresh read-only collection, every source failing
independently, Performance gated on configuration, one forced token refresh,
page caps, and a strict read-only call boundary."""

from __future__ import annotations

import uuid
from datetime import date
from types import SimpleNamespace

import pytest

from app.core.config import get_settings
from app.models.enums import GmbProfileSyncStatus, ReviewSyncStatus
from app.models.gmb_location import GmbLocation
from app.services.audit.collector import _AUDIT_GOOGLE_METHODS, AuditCollector
from app.services.audit.snapshot import Source, SourceState
from app.services.google_client import (
    GoogleAuthExpiredError,
    GooglePermissionDeniedError,
    GoogleRateLimitedError,
)
from tests.audit_test_utils import raw_attributes, raw_categories, raw_daily_metrics, raw_media, raw_posts, raw_profile, raw_reviews
from tests.fake_google_client import FakeGoogleBusinessProfileClient

pytestmark = pytest.mark.asyncio

QUALIFIED = "accounts/1/locations/67890"
WRITE_METHODS = {"create_local_post", "patch_local_post", "delete_local_post", "update_review_reply"}


class FakeOAuth:
    def __init__(self, google: FakeGoogleBusinessProfileClient) -> None:
        self.forced = 0
        self._google = google

    async def get_valid_access_token(self, account):
        return "token-1"

    async def force_refresh_access_token(self, account):
        self.forced += 1
        return f"token-refreshed-{self.forced}"


class FakeContexts:
    def __init__(self, context=None) -> None:
        self._context = context

    async def get_by_location_id(self, location_id):
        return self._context


class FakeOwnerServices:
    def __init__(self, names=()) -> None:
        self._rows = [SimpleNamespace(name=n, active=True) for n in names]

    async def list_for_location(self, location_id):
        return self._rows


def _google() -> FakeGoogleBusinessProfileClient:
    g = FakeGoogleBusinessProfileClient()
    g.audit_profile = raw_profile()
    g.categories_by_name = {c["name"]: c for c in raw_categories()}
    g.review_pages[QUALIFIED] = [{"reviews": raw_reviews(20), "totalReviewCount": 20, "averageRating": 4.7}]
    g.audit_post_pages = [(raw_posts(6), None)]
    g.media_pages = [raw_media()]
    g.customer_media_count = 7
    set_raw, available = raw_attributes()
    g.location_attributes, g.available_attributes = set_raw, available
    g.google_updated = {"diffMask": "", "pendingMask": "profile"}
    return g


def _location() -> GmbLocation:
    return GmbLocation(
        id=uuid.uuid4(), gmb_account_id=uuid.uuid4(), google_location_resource=QUALIFIED, enabled=True,
        review_sync_status=ReviewSyncStatus.OK, profile_sync_status=GmbProfileSyncStatus.OK,
    )


def _account():
    return SimpleNamespace(id=uuid.uuid4(), scope="openid email https://www.googleapis.com/auth/business.manage")


async def _collect(g, *, settings=None, context=None, owner=()):
    settings = settings or get_settings()
    oauth = FakeOAuth(g)
    collector = AuditCollector(settings=settings, google_client=g, oauth_service=oauth,
                               context_repo=FakeContexts(context), owner_service_repo=FakeOwnerServices(owner))
    return await collector.collect(location=_location(), account=_account()), oauth


async def test_collects_every_enabled_source():
    snap, _ = await _collect(_google())
    states = {s: r.state for s, r in snap.sources.items()}
    for s in (Source.PROFILE, Source.CATEGORIES, Source.GOOGLE_UPDATED, Source.ATTRIBUTES, Source.REVIEWS,
              Source.LOCAL_POSTS, Source.MEDIA, Source.SENDLO_CONFIG):
        assert states[s] == SourceState.OK, s
    assert states[Source.PERFORMANCE] == SourceState.UNAVAILABLE
    assert snap.sources[Source.PERFORMANCE].reason == "performance_api_not_enabled"
    # profile + categories
    assert snap.profile.title == "Skyra Beauty Parlour"
    assert snap.profile.primary_category.display_name == "Beauty Salon"
    assert [c.display_name for c in snap.profile.additional_categories] == ["Hair Salon"]
    assert {s.name for s in snap.profile.services} >= {"Haircut", "Hair coloring", "Facials"}
    assert snap.catalog.service_types["job_type_id:waxing"] == "Waxing"
    # reviews: Google's own summary fields, not the page length
    assert snap.reviews.total_count == 20 and snap.reviews.average_rating == 4.7 and len(snap.reviews.items) == 20
    assert len(snap.posts.items) == 6
    assert snap.media.owner_total == 12 and snap.media.customer_total == 7
    assert len(snap.attributes.set_values) == 4 and len(snap.attributes.available) == 5
    assert snap.google_updated.pending_fields == ["profile"]
    assert snap.sendlo.account_scope.endswith("business.manage")


async def test_bare_resource_is_used_for_business_information_calls():
    g = _google()
    g.audit_profile = None
    g.profile_by_resource = {"locations/67890": raw_profile()}
    snap, _ = await _collect(g)
    assert snap.profile.title == "Skyra Beauty Parlour"


@pytest.mark.parametrize("attr,source", [
    ("google_updated", Source.GOOGLE_UPDATED),
    ("location_attributes", Source.ATTRIBUTES),
    ("customer_media_count", None),  # optional sub-call: media stays OK
])
async def test_single_source_failure_is_isolated(attr, source):
    g = _google()
    setattr(g, attr, GooglePermissionDeniedError("403"))
    snap, _ = await _collect(g)
    if source is not None:
        assert snap.sources[source].state == SourceState.FAILED
        assert snap.sources[source].reason == "permission_denied"
    assert snap.sources[Source.PROFILE].state == SourceState.OK
    assert snap.sources[Source.MEDIA].state == SourceState.OK
    assert snap.sources[Source.REVIEWS].state == SourceState.OK


async def test_review_and_post_and_media_failures_are_independent():
    g = _google()
    g.review_pages[QUALIFIED] = [GoogleRateLimitedError("429")]
    g.audit_post_pages = [GooglePermissionDeniedError("403")]
    g.media_pages = [GooglePermissionDeniedError("403")]
    snap, _ = await _collect(g)
    assert snap.sources[Source.REVIEWS].reason == "rate_limited"
    assert snap.sources[Source.LOCAL_POSTS].state == SourceState.FAILED
    assert snap.sources[Source.MEDIA].state == SourceState.FAILED
    assert snap.sources[Source.PROFILE].state == SourceState.OK
    assert snap.reviews is None and snap.posts is None and snap.media is None


async def test_profile_failure_skips_categories_but_not_other_sources():
    g = _google()
    g.audit_profile = GooglePermissionDeniedError("403")
    snap, _ = await _collect(g)
    assert snap.sources[Source.PROFILE].state == SourceState.FAILED
    assert snap.sources[Source.CATEGORIES].state == SourceState.SKIPPED
    assert snap.sources[Source.REVIEWS].state == SourceState.OK
    assert snap.profile is None


async def test_401_triggers_exactly_one_forced_refresh_for_the_run():
    g = _google()
    g.google_updated = GoogleAuthExpiredError("401")  # every call to it raises 401
    snap, oauth = await _collect(g)
    assert oauth.forced == 1
    assert snap.sources[Source.GOOGLE_UPDATED].state == SourceState.FAILED
    assert snap.sources[Source.GOOGLE_UPDATED].reason == "auth_expired"
    assert snap.sources[Source.PROFILE].state == SourceState.OK


async def test_review_page_cap_marks_truncated():
    g = _google()
    settings = get_settings().model_copy(update={"gmb_audit_review_max_pages": 2})
    g.review_pages[QUALIFIED] = [
        {"reviews": raw_reviews(3), "totalReviewCount": 500, "averageRating": 4.1, "nextPageToken": "a"},
        {"reviews": raw_reviews(3), "nextPageToken": "b"},
    ]
    snap, _ = await _collect(g, settings=settings)
    assert snap.sources[Source.REVIEWS].state == SourceState.TRUNCATED
    assert snap.sources[Source.REVIEWS].confidence == 0.8
    assert snap.reviews.total_count == 500 and len(snap.reviews.items) == 6


async def test_performance_available_when_enabled():
    g = _google()
    settings = get_settings().model_copy(update={"gmb_audit_performance_enabled": True})
    g.daily_metrics = raw_daily_metrics(start=date(2025, 9, 1), end=date(2026, 10, 7))
    g.keyword_pages = [{"searchKeywordsCounts": [{"searchKeyword": "hair salon vashi", "insightsValue": {"value": "40"}}]}]
    snap, _ = await _collect(g, settings=settings)
    assert snap.sources[Source.PERFORMANCE].state == SourceState.OK
    assert snap.performance.daily["CALL_CLICKS"]
    assert snap.performance.keywords[0].keyword == "hair salon vashi" and snap.performance.keywords[0].value == 40
    assert "fetch_daily_metrics" in g.audit_call_log


async def test_performance_disabled_makes_no_call():
    g = _google()
    snap, _ = await _collect(g)
    assert "fetch_daily_metrics" not in g.audit_call_log
    assert snap.performance is None


async def test_performance_403_is_unavailable_not_failed():
    g = _google()
    g.daily_metrics = GooglePermissionDeniedError("403 API not enabled")
    settings = get_settings().model_copy(update={"gmb_audit_performance_enabled": True})
    snap, _ = await _collect(g, settings=settings)
    assert snap.sources[Source.PERFORMANCE].state == SourceState.UNAVAILABLE
    assert snap.sources[Source.PERFORMANCE].reason == "performance_permission_denied"


async def test_sendlo_config_is_optional_enrichment():
    context = SimpleNamespace(business_name="Skyra", category="Salon", language="en", logo_object_key="k.png")
    snap, _ = await _collect(_google(), context=context, owner=("Facials", "Threading"))
    assert snap.sendlo.owner_services == ["Facials", "Threading"] and snap.sendlo.has_logo
    snap2, _ = await _collect(_google())
    assert snap2.sendlo.owner_services == [] and snap2.sendlo.business_name is None


async def test_collector_calls_only_read_methods():
    g = _google()
    g.audit_profile = None
    g.profile_by_resource = {"locations/67890": raw_profile()}
    await _collect(g, settings=get_settings().model_copy(update={"gmb_audit_performance_enabled": True}))
    assert set(g.audit_call_log) <= set(_AUDIT_GOOGLE_METHODS)
    assert not g.create_local_post_call_log and not g.patch_local_post_call_log
    assert not g.delete_local_post_call_log and not g.update_review_reply_call_log
    assert g.get_location_calls == 0  # the sync/refresh profile call is never used by the audit
