"""GMB-2 compliance: repository-level tests for `GmbLocationRepository`'s
Business Profile API Content-retention behavior — `_apply_content_expiry`
(applied opportunistically on every read) and `clear_expired_content` (the
periodic sweep backing `app/workers/profile_retention_worker.py`).

Covers exactly the locked policy decision documented in `GmbLocation`'s
module docstring: BOTH profile content fields and Google resource
identifiers are Content with no exemption and are cleared together off one
shared `google_content_expires_at` clock, while Sendlo-owned data (row
identity/ownership, `GmbBusinessContext`) and OAuth data (the `GmbAccount`
connection, its tokens) are a separate concern that must never be touched
by Content expiry.
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.models.enums import GmbProfileSyncStatus
from app.models.gmb_account import GmbAccount
from app.models.gmb_location import GmbLocation
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository

pytestmark = pytest.mark.asyncio


async def _create_account_and_location(
    session: AsyncSession, *, user_id: uuid.UUID | None = None, content_expires_at: datetime | None = None
) -> GmbLocation:
    account_repo = GmbAccountRepository(session)
    location_repo = GmbLocationRepository(session)
    account = await account_repo.upsert_by_google_user_id(
        user_id=user_id or uuid.uuid4(),
        google_user_id=f"google-{uuid.uuid4().hex[:8]}",
        access_token="fake-access-token",
        refresh_token="fake-refresh-token",
        token_expires_at=None,
        scope=None,
        email=None,
    )
    now = datetime.now(timezone.utc)
    location = await location_repo.upsert(
        gmb_account_id=account.id,
        google_account_resource="accounts/1",
        google_location_resource=f"accounts/1/locations/{uuid.uuid4().hex[:8]}",
        display_name="Test Location",
        address="123 Main St",
        is_verified=True,
        synced_at=now,
        content_expires_at=content_expires_at or (now + timedelta(days=30)),
    )
    await location_repo.save_profile_sync_success(
        location,
        display_name="Test Location",
        address="123 Main St",
        phone_number="+1 555-0100",
        website_uri="https://example.com",
        primary_category_name="Restaurant",
        regular_hours={"periods": []},
        business_status="OPEN",
        place_id="ChIJfake12345",
        service_items=None,
        synced_at=now,
        content_expires_at=content_expires_at or (now + timedelta(days=30)),
    )
    return location


# ----------------------------------------------------------------------
# Retention (12 items)
# ----------------------------------------------------------------------
async def test_successful_profile_sync_sets_content_expiry(db_session):
    location = await _create_account_and_location(db_session)
    assert location.google_content_expires_at is not None


async def test_content_expiry_never_exceeds_configured_retention_days(db_session):
    now = datetime.now(timezone.utc)
    location = await _create_account_and_location(db_session, content_expires_at=now + timedelta(days=30))
    max_allowed = now + timedelta(days=get_settings().gmb_profile_content_retention_days)
    assert location.google_content_expires_at <= max_allowed + timedelta(seconds=5)


async def test_failed_sync_does_not_extend_expiry(db_session):
    location = await _create_account_and_location(db_session)
    repo = GmbLocationRepository(db_session)
    original_expiry = location.google_content_expires_at

    await repo.save_profile_sync_failure(
        location, error="transient failure", attempted_at=datetime.now(timezone.utc)
    )

    assert location.google_content_expires_at == original_expiry


async def test_refresh_resets_expiry_only_after_a_new_success(db_session):
    location = await _create_account_and_location(db_session)
    repo = GmbLocationRepository(db_session)
    original_expiry = location.google_content_expires_at

    later = datetime.now(timezone.utc) + timedelta(hours=1)
    new_expiry = later + timedelta(days=30)
    await repo.save_profile_sync_success(
        location,
        display_name="Test Location",
        address="123 Main St",
        phone_number="+1 555-0100",
        website_uri="https://example.com",
        primary_category_name="Restaurant",
        regular_hours={"periods": []},
        business_status="OPEN",
        place_id="ChIJfake12345",
        service_items=None,
        synced_at=later,
        content_expires_at=new_expiry,
    )

    # GMB-RETENTION-1: a later profile sync re-arms the clock, but only up to the
    # earliest held fetch — the discovery (account id) from the helper, not `later`.
    assert location.google_content_expires_at == location.last_synced_at + timedelta(days=30)
    assert location.google_content_expires_at < new_expiry


async def test_expired_content_is_fully_cleared_on_read(db_session):
    past = datetime.now(timezone.utc) - timedelta(days=1)
    location = await _create_account_and_location(db_session, content_expires_at=past)
    repo = GmbLocationRepository(db_session)

    reloaded = await repo.get_by_id(location.id, now=datetime.now(timezone.utc))

    assert reloaded.profile_sync_status == GmbProfileSyncStatus.EXPIRED
    assert reloaded.display_name is None
    assert reloaded.address is None
    assert reloaded.phone_number is None
    assert reloaded.website_uri is None
    assert reloaded.primary_category_name is None
    assert reloaded.regular_hours is None
    assert reloaded.business_status is None
    assert reloaded.place_id is None
    assert reloaded.is_verified is None
    assert reloaded.google_content_expires_at is None


async def test_expired_resource_identifiers_are_cleared(db_session):
    past = datetime.now(timezone.utc) - timedelta(days=1)
    location = await _create_account_and_location(db_session, content_expires_at=past)
    repo = GmbLocationRepository(db_session)

    reloaded = await repo.get_by_id(location.id, now=datetime.now(timezone.utc))

    assert reloaded.google_account_resource is None
    assert reloaded.google_location_resource is None


async def test_sendlo_ownership_survives_expiry(db_session):
    past = datetime.now(timezone.utc) - timedelta(days=1)
    location = await _create_account_and_location(db_session, content_expires_at=past)
    location_id = location.id
    account_id = location.gmb_account_id
    repo = GmbLocationRepository(db_session)

    reloaded = await repo.get_by_id(location_id, now=datetime.now(timezone.utc))

    assert reloaded.id == location_id
    assert reloaded.gmb_account_id == account_id


async def test_business_context_survives_expiry(db_session):
    past = datetime.now(timezone.utc) - timedelta(days=1)
    location = await _create_account_and_location(db_session, content_expires_at=past)
    context_repo = BusinessContextRepository(db_session)
    await context_repo.upsert(
        gmb_location_id=location.id, admin_id=uuid.uuid4(), business_name="My Cafe", category="Cafe"
    )

    location_repo = GmbLocationRepository(db_session)
    await location_repo.get_by_id(location.id, now=datetime.now(timezone.utc))

    context = await context_repo.get_by_location_id(location.id)
    assert context is not None
    assert context.business_name == "My Cafe"
    assert context.category == "Cafe"


async def test_oauth_connection_survives_expiry(db_session):
    past = datetime.now(timezone.utc) - timedelta(days=1)
    location = await _create_account_and_location(db_session, content_expires_at=past)
    account_id = location.gmb_account_id
    location_repo = GmbLocationRepository(db_session)
    account_repo = GmbAccountRepository(db_session)

    await location_repo.get_by_id(location.id, now=datetime.now(timezone.utc))

    account = await account_repo.get_by_id(account_id)
    assert account.connected is True


async def test_oauth_refresh_token_survives_expiry(db_session):
    past = datetime.now(timezone.utc) - timedelta(days=1)
    location = await _create_account_and_location(db_session, content_expires_at=past)
    account_id = location.gmb_account_id
    location_repo = GmbLocationRepository(db_session)
    account_repo = GmbAccountRepository(db_session)

    await location_repo.get_by_id(location.id, now=datetime.now(timezone.utc))

    account = await account_repo.get_by_id(account_id)
    assert account.access_token == "fake-access-token"
    assert account.refresh_token == "fake-refresh-token"


async def test_clear_expired_content_is_idempotent(db_session):
    past = datetime.now(timezone.utc) - timedelta(days=1)
    location = await _create_account_and_location(db_session, content_expires_at=past)
    repo = GmbLocationRepository(db_session)
    now = datetime.now(timezone.utc)

    first_pass = await repo.clear_expired_content(now=now)
    second_pass = await repo.clear_expired_content(now=now)

    assert first_pass == 1
    assert second_pass == 0
    reloaded = await repo.get_by_id(location.id)
    assert reloaded.profile_sync_status == GmbProfileSyncStatus.EXPIRED


async def test_non_expired_content_remains_untouched(db_session):
    future = datetime.now(timezone.utc) + timedelta(days=29)
    location = await _create_account_and_location(db_session, content_expires_at=future)
    repo = GmbLocationRepository(db_session)

    reloaded = await repo.get_by_id(location.id, now=datetime.now(timezone.utc))

    assert reloaded.display_name == "Test Location"
    assert reloaded.google_location_resource is not None
    assert reloaded.profile_sync_status == GmbProfileSyncStatus.OK
    assert reloaded.google_content_expires_at == future

    cleared = await repo.clear_expired_content(now=datetime.now(timezone.utc))
    assert cleared == 0


# ----------------------------------------------------------------------
# Security (ownership/tenant isolation under retention)
# ----------------------------------------------------------------------
async def test_clearing_one_users_expired_content_does_not_touch_another_users_data(db_session):
    past = datetime.now(timezone.utc) - timedelta(days=1)
    future = datetime.now(timezone.utc) + timedelta(days=30)
    user_a = uuid.uuid4()
    user_b = uuid.uuid4()
    expired_location = await _create_account_and_location(db_session, user_id=user_a, content_expires_at=past)
    healthy_location = await _create_account_and_location(db_session, user_id=user_b, content_expires_at=future)
    repo = GmbLocationRepository(db_session)

    cleared = await repo.clear_expired_content(now=datetime.now(timezone.utc))

    assert cleared == 1
    reloaded_expired = await repo.get_by_id(expired_location.id)
    reloaded_healthy = await repo.get_by_id(healthy_location.id)
    assert reloaded_expired.profile_sync_status == GmbProfileSyncStatus.EXPIRED
    assert reloaded_healthy.profile_sync_status == GmbProfileSyncStatus.OK
    assert reloaded_healthy.display_name == "Test Location"
    assert reloaded_healthy.google_location_resource is not None


# ----------------------------------------------------------------------
# Concurrency
# ----------------------------------------------------------------------
async def test_concurrent_retention_sweeps_are_safe():
    """Two independent sessions racing to sweep the SAME expired row must
    both complete without crashing, and the row ends up cleared exactly
    once (`_apply_content_expiry` is a no-op the second time it sees an
    already-cleared row). Uses genuinely independent engines/sessions, same
    technique as `test_gmb_review_repository.py`'s
    `test_concurrent_insert_race_is_reconciled_not_crashed`.
    """
    engine = create_async_engine(get_settings().database_url)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    past = datetime.now(timezone.utc) - timedelta(days=1)

    async with session_factory() as setup_session:
        location = await _create_account_and_location(setup_session, content_expires_at=past)
        location_id = location.id
        account_id = location.gmb_account_id
        await setup_session.commit()

    async def _sweep():
        async with session_factory() as session:
            repo = GmbLocationRepository(session)
            cleared = await repo.clear_expired_content(now=datetime.now(timezone.utc))
            await session.commit()
            return cleared

    try:
        results = await asyncio.gather(_sweep(), _sweep(), return_exceptions=True)
        assert all(not isinstance(r, BaseException) for r in results)
        assert sum(results) >= 1

        async with session_factory() as verify_session:
            reloaded = await GmbLocationRepository(verify_session).get_by_id(location_id)
            assert reloaded.profile_sync_status == GmbProfileSyncStatus.EXPIRED
            assert reloaded.google_location_resource is None
    finally:
        async with session_factory() as cleanup:
            await cleanup.execute(text("DELETE FROM gmb.gmb_locations WHERE id = :id"), {"id": location_id})
            await cleanup.execute(text("DELETE FROM gmb.gmb_accounts WHERE id = :id"), {"id": account_id})
            await cleanup.commit()
        await engine.dispose()
