"""Usage & Limits Tracking, Phase 9: `UsageQueryService` — the read side
`GET /usage`/`GET /usage/{metric}` and the admin `/internal/usage/*` routes
both sit on top of.
"""

import uuid
from datetime import date, datetime, timezone

import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.core.free_tier import FREE_TIER_LIMITS
from app.models.usage_ledger import UsageLedger
from app.models.usage_period import UsagePeriod
from app.repositories.usage_ledger_repository import UsageLedgerRepository
from app.repositories.usage_period_repository import UsagePeriodRepository
from app.services.usage_query_service import UsageQueryService
from sendlo_shared.cache import EntitlementCacheEntry, entitlement_cache_key
from sendlo_shared.exceptions import NotFoundException
from sendlo_shared.redis import RedisClient
from sendlo_shared.usage import current_usage_period

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def redis_client():
    client = RedisClient(get_settings().redis_url)
    yield client
    await client.close()


def _service(db_session, redis_client) -> UsageQueryService:
    return UsageQueryService(
        period_repo=UsagePeriodRepository(db_session), ledger_repo=UsageLedgerRepository(db_session),
        redis_client=redis_client,
    )


async def test_summary_with_no_entitlement_cache_uses_free_tier_defaults_and_zero_used(db_session, redis_client):
    service = _service(db_session, redis_client)
    user_id = uuid.uuid4()

    summary = await service.get_summary(user_id)

    by_metric = {m.metric: m for m in summary}
    assert set(by_metric) == {"monthly_messages", "monthly_dm", "monthly_comments", "automation_runs"}
    assert by_metric["monthly_dm"].limit == FREE_TIER_LIMITS["monthly_dm"]
    assert by_metric["monthly_dm"].used == 0
    assert by_metric["monthly_dm"].remaining == FREE_TIER_LIMITS["monthly_dm"]


async def test_summary_reflects_the_current_entitlement_cache_immediately(db_session, redis_client):
    service = _service(db_session, redis_client)
    user_id = uuid.uuid4()
    await redis_client.set_json(
        entitlement_cache_key(str(user_id)),
        EntitlementCacheEntry(subscription_active=True, limits={"monthly_dm": 500}).model_dump(mode="json"),
    )

    summary = await service.get_summary(user_id)

    dm = next(m for m in summary if m.metric == "monthly_dm")
    assert dm.limit == 500


async def test_used_reflects_ledger_rows_in_the_current_period(db_session, redis_client):
    service = _service(db_session, redis_client)
    user_id = uuid.uuid4()
    period_start, period_end = current_usage_period()
    period = await UsagePeriodRepository(db_session).create(
        UsagePeriod(user_id=user_id, period_start=period_start, period_end=period_end, is_current=True)
    )
    db_session.add(
        UsageLedger(
            event_id=str(uuid.uuid4()), user_id=user_id, usage_period_id=period.id, metric="monthly_dm",
            quantity=7, occurred_at=datetime.now(timezone.utc), source_event_name="dm.sent",
        )
    )
    await db_session.flush()

    dm = await service.get_metric(user_id, "monthly_dm")

    assert dm.used == 7
    assert dm.remaining == FREE_TIER_LIMITS["monthly_dm"] - 7


async def test_unlimited_sentinel_reports_remaining_as_minus_one(db_session, redis_client):
    service = _service(db_session, redis_client)
    user_id = uuid.uuid4()
    await redis_client.set_json(
        entitlement_cache_key(str(user_id)),
        EntitlementCacheEntry(subscription_active=True, limits={"automation_runs": -1}).model_dump(mode="json"),
    )

    result = await service.get_metric(user_id, "automation_runs")

    assert result.limit == -1
    assert result.remaining == -1


async def test_unknown_metric_raises_not_found(db_session, redis_client):
    service = _service(db_session, redis_client)

    with pytest.raises(NotFoundException):
        await service.get_metric(uuid.uuid4(), "not_a_real_metric")


async def test_resource_type_metric_is_not_a_usage_metric(db_session, redis_client):
    """`accounts` is a resource-count metric (Phase 5), not a usage/flow
    metric this service tracks periods/ledgers for - must 404, not silently
    report zero-everything."""
    service = _service(db_session, redis_client)

    with pytest.raises(NotFoundException):
        await service.get_metric(uuid.uuid4(), "accounts")


async def test_platform_summary_only_counts_current_periods(db_session, redis_client):
    service = _service(db_session, redis_client)
    period_repo = UsagePeriodRepository(db_session)
    current_start, current_end = current_usage_period()

    # Delta-based, not an absolute count: this is a real, shared dev
    # database that other tests (and other runs) also commit real ledger
    # rows into for the current period - only the CHANGE this test itself
    # causes is something it can assert on reliably.
    used_before = next(m for m in await service.get_platform_summary() if m.metric == "monthly_dm").used

    current_user = uuid.uuid4()
    current_period = await period_repo.create(
        UsagePeriod(user_id=current_user, period_start=current_start, period_end=current_end, is_current=True)
    )
    stale_user = uuid.uuid4()
    stale_period = await period_repo.create(
        UsagePeriod(
            user_id=stale_user, period_start=datetime(2020, 1, 1, tzinfo=timezone.utc),
            period_end=datetime(2020, 2, 1, tzinfo=timezone.utc), is_current=False,
        )
    )
    db_session.add_all([
        UsageLedger(
            event_id=str(uuid.uuid4()), user_id=current_user, usage_period_id=current_period.id,
            metric="monthly_dm", quantity=3, occurred_at=datetime.now(timezone.utc), source_event_name="dm.sent",
        ),
        UsageLedger(
            event_id=str(uuid.uuid4()), user_id=stale_user, usage_period_id=stale_period.id,
            metric="monthly_dm", quantity=100, occurred_at=datetime.now(timezone.utc), source_event_name="dm.sent",
        ),
    ])
    await db_session.flush()

    platform = await service.get_platform_summary()

    dm = next(m for m in platform if m.metric == "monthly_dm")
    assert dm.used == used_before + 3  # the stale (superseded) period's 100 is excluded


async def test_platform_history_returns_registry_labeled_points(db_session, redis_client):
    """Super Admin Control Plane project, Part J3. Uses a fixed past date
    (see `test_usage_ledger_repository.py`'s convention) so this doesn't
    need delta arithmetic against the shared dev DB."""
    service = _service(db_session, redis_client)
    day = date(2020, 5, 20)
    at = datetime(2020, 5, 20, 10, 0, 0, tzinfo=timezone.utc)
    user_id = uuid.uuid4()
    period = await UsagePeriodRepository(db_session).create(
        UsagePeriod(user_id=user_id, period_start=at, period_end=at, is_current=False)
    )
    db_session.add(
        UsageLedger(
            event_id=str(uuid.uuid4()), user_id=user_id, usage_period_id=period.id, metric="monthly_dm",
            quantity=4, occurred_at=at, source_event_name="dm.sent",
        )
    )
    await db_session.flush()

    points = await service.get_platform_history(date_from=day, date_to=day)

    assert len(points) == 1
    point = points[0]
    assert point.day == day
    assert point.metric == "monthly_dm"
    assert point.used == 4
    assert point.label  # labeled from METRIC_REGISTRY, not a bare key
    assert point.unit


async def test_platform_history_is_empty_outside_the_window(db_session, redis_client):
    service = _service(db_session, redis_client)
    empty_day = date(1999, 1, 1)

    points = await service.get_platform_history(date_from=empty_day, date_to=empty_day)

    assert points == []


# ----------------------------------------------------------------------
# `list_users_over_threshold` (Notification Platform project, Gate 6) —
# the usage-threshold scheduled check's batched source query.
# ----------------------------------------------------------------------
async def _add_usage(db_session, *, user_id: uuid.UUID, metric: str, quantity: int) -> datetime:
    period_start, period_end = current_usage_period()
    period = await UsagePeriodRepository(db_session).create(
        UsagePeriod(user_id=user_id, period_start=period_start, period_end=period_end, is_current=True)
    )
    db_session.add(
        UsageLedger(
            event_id=str(uuid.uuid4()), user_id=user_id, usage_period_id=period.id, metric=metric,
            quantity=quantity, occurred_at=datetime.now(timezone.utc), source_event_name="dm.sent",
        )
    )
    await db_session.flush()
    return period_start


async def test_list_users_over_threshold_finds_a_user_past_the_percentage(db_session, redis_client):
    service = _service(db_session, redis_client)
    user_id = uuid.uuid4()
    await redis_client.set_json(
        entitlement_cache_key(str(user_id)),
        EntitlementCacheEntry(subscription_active=True, limits={"monthly_dm": 100}).model_dump(mode="json"),
    )
    period_start = await _add_usage(db_session, user_id=user_id, metric="monthly_dm", quantity=85)

    hits = await service.list_users_over_threshold(threshold_percent=80.0)

    hit = next(h for h in hits if h.user_id == user_id and h.metric == "monthly_dm")
    assert hit.used == 85
    assert hit.limit == 100
    assert hit.percent == pytest.approx(85.0)
    assert hit.period_start == period_start

    await redis_client.delete(entitlement_cache_key(str(user_id)))


async def test_list_users_over_threshold_excludes_a_user_below_the_percentage(db_session, redis_client):
    service = _service(db_session, redis_client)
    user_id = uuid.uuid4()
    await redis_client.set_json(
        entitlement_cache_key(str(user_id)),
        EntitlementCacheEntry(subscription_active=True, limits={"monthly_dm": 100}).model_dump(mode="json"),
    )
    await _add_usage(db_session, user_id=user_id, metric="monthly_dm", quantity=10)

    hits = await service.list_users_over_threshold(threshold_percent=80.0)

    assert not any(h.user_id == user_id for h in hits)

    await redis_client.delete(entitlement_cache_key(str(user_id)))


async def test_list_users_over_threshold_skips_unlimited_plans(db_session, redis_client):
    service = _service(db_session, redis_client)
    user_id = uuid.uuid4()
    await redis_client.set_json(
        entitlement_cache_key(str(user_id)),
        EntitlementCacheEntry(subscription_active=True, limits={"monthly_dm": -1}).model_dump(mode="json"),
    )
    await _add_usage(db_session, user_id=user_id, metric="monthly_dm", quantity=999999)

    hits = await service.list_users_over_threshold(threshold_percent=80.0)

    assert not any(h.user_id == user_id for h in hits)  # -1 (unlimited) can never "reach" a threshold

    await redis_client.delete(entitlement_cache_key(str(user_id)))


async def test_list_users_over_threshold_falls_back_when_no_cache_entry_exists(db_session, redis_client):
    """No per-user cache entry — `_batch_get_limits` must still resolve
    SOME positive limit (via `entitlement:free_plan` if present in this
    shared dev Redis, else the hardcoded `FREE_TIER_LIMITS` disaster-
    recovery constant) rather than silently treating the user as having no
    limit at all. Not pinned to a specific fallback tier's exact value —
    this is a shared dev Redis instance, and either real tier is a correct
    outcome; what matters is that the batched path doesn't diverge from
    `get_effective_limits`'s own single-user fallback behavior."""
    service = _service(db_session, redis_client)
    user_id = uuid.uuid4()
    # Comfortably exceeds any plausible real or default limit for this metric.
    await _add_usage(db_session, user_id=user_id, metric="monthly_dm", quantity=FREE_TIER_LIMITS["monthly_dm"] * 10)

    hits = await service.list_users_over_threshold(threshold_percent=80.0)

    hit = next(h for h in hits if h.user_id == user_id and h.metric == "monthly_dm")
    assert hit.limit > 0
    assert hit.percent >= 80.0
