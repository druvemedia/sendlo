"""End-to-end tests for `reply_automation_worker` — against real Postgres
(same posture as `test_review_sync_worker.py`: `run_once` opens its own DB
session against the shared `database` engine, so these tests create rows
via `database.session_scope()` directly, not the rolled-back `db_session`
fixture, and clean up explicitly afterward). Google is faked via
`FakeGoogleBusinessProfileClient` monkeypatched onto the worker module's
singleton; Redis uses the real local instance (a fail-closed lock needs a
real acquire/release, not a fake).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import delete

from app.core.config import get_settings
from app.core.redis import redis_client
from app.db.session import database
from app.models.automation_settings import GmbAutomationSettings
from app.models.gmb_account import GmbAccount
from app.models.gmb_location import GmbLocation
from app.models.gmb_reply_generation_attempt import GmbReplyGenerationAttempt
from app.models.gmb_review import GmbReview
from app.models.reply_automation_consent import GmbReplyAutomationConsent
from app.repositories.automation_settings_repository import AutomationSettingsRepository
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_review_repository import GmbReviewRepository
from app.repositories.reply_automation_consent_repository import GmbReplyAutomationConsentRepository
from app.workers import reply_automation_worker
from tests.fake_google_client import FakeGoogleBusinessProfileClient

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture(autouse=True)
async def _dispose_shared_engine_between_tests():
    """Same fix `test_review_sync_worker.py` applies for `database`, for
    the identical reason, extended here to `redis_client` too (this
    worker, unlike `review_sync_worker`, actually uses it — the fail-
    closed automation lock): both are module-level singleton connection
    pools shared by every test in this file, but pytest-asyncio opens a
    new event loop per test function by default — a pooled connection
    checked back in at the end of one test would otherwise be handed to a
    later test on a different (closed) loop, breaking asyncpg/redis-py
    alike. Disposing/closing after every test forces a fresh connection
    next time."""
    yield
    await database.dispose()
    await redis_client.close()


@pytest_asyncio.fixture
async def fake_google(monkeypatch):
    fake = FakeGoogleBusinessProfileClient()
    monkeypatch.setattr(reply_automation_worker, "google_client", fake)
    return fake


async def _create_consented_location(
    *,
    star_rating: int = 5,
    comment: str = "Wonderful, truly excellent service!",
    # GMB-9K: `None` (default) matches every existing caller unchanged —
    # pass a string to seed a review Google already has a reply on.
    google_reply_comment: str | None = None,
):
    google_location_resource = f"accounts/1/locations/{uuid.uuid4().hex[:8]}"
    async with database.session_scope() as session:
        account_repo = GmbAccountRepository(session)
        location_repo = GmbLocationRepository(session)
        account = await account_repo.upsert_by_google_user_id(
            user_id=uuid.uuid4(),
            google_user_id=f"google-{uuid.uuid4().hex[:8]}",
            access_token="fake-token",
            refresh_token="fake-refresh",
            token_expires_at=None,
            scope=None,
            email=None,
        )
        now = datetime.now(timezone.utc)
        location = await location_repo.upsert(
            gmb_account_id=account.id,
            google_account_resource="accounts/1",
            google_location_resource=google_location_resource,
            display_name="Test Location",
            address=None,
            is_verified=None,
            synced_at=now,
            content_expires_at=now + timedelta(days=30),
        )
        await location_repo.set_enabled(location, enabled=True)

        await AutomationSettingsRepository(session).set_reply_mode(location.id, "AUTO_4_5")
        owner_id = uuid.uuid4()
        await GmbReplyAutomationConsentRepository(session).create(
            gmb_location_id=location.id,
            granted_by_user_id=owner_id,
            mode="AUTO_4_5",
            min_rating=4,
            consent_text_version="test-version",
            effective_from=now,
            granted_at=now,
        )

        review_resource = f"{google_location_resource}/reviews/rev-1"
        review, _, _ = await GmbReviewRepository(session).upsert_from_google(
            gmb_location_id=location.id,
            google_review_id="rev-1",
            google_review_resource=review_resource,
            reviewer_display_name="Amit K.",
            reviewer_profile_photo_url=None,
            reviewer_anonymous=False,
            star_rating=star_rating,
            comment=comment,
            google_create_time=now,
            google_update_time=now,
            google_reply_comment=google_reply_comment,
            google_reply_update_time=None,
            google_reply_state=None,
            google_policy_violation=None,
            google_review_reply_url=None,
            last_synced_at=now,
            content_retention_expires_at=now + timedelta(days=30),
        )
        return location.id, account.id, review.id, review_resource


async def _cleanup(location_id: uuid.UUID, account_id: uuid.UUID) -> None:
    async with database.session_scope() as session:
        await session.execute(
            delete(GmbReplyGenerationAttempt).where(GmbReplyGenerationAttempt.gmb_location_id == location_id)
        )
        await session.execute(delete(GmbReview).where(GmbReview.gmb_location_id == location_id))
        await session.execute(
            delete(GmbReplyAutomationConsent).where(GmbReplyAutomationConsent.gmb_location_id == location_id)
        )
        await session.execute(
            delete(GmbAutomationSettings).where(GmbAutomationSettings.gmb_location_id == location_id)
        )
        await session.execute(delete(GmbLocation).where(GmbLocation.id == location_id))
        await session.execute(delete(GmbAccount).where(GmbAccount.id == account_id))


async def test_run_once_finds_and_publishes_an_eligible_review(fake_google):
    from app.repositories.gmb_reply_generation_attempt_repository import (
        GmbReplyGenerationAttemptRepository,
    )

    location_id, account_id, review_id, resource = await _create_consented_location()
    try:
        processed = await reply_automation_worker.run_once(settings=get_settings())

        assert processed == 1
        assert fake_google.update_review_reply_calls == 1
        async with database.session_scope() as session:
            attempt = await GmbReplyGenerationAttemptRepository(session).get_current(review_id)
            assert attempt is not None
            assert attempt.workflow_status == "PUBLISHED"
            assert attempt.origin == "AUTOMATION"
    finally:
        await _cleanup(location_id, account_id)


async def test_run_once_returns_zero_when_nothing_is_eligible(fake_google):
    """No consented location at all — an empty scan is a clean no-op, not
    an error."""
    processed = await reply_automation_worker.run_once(settings=get_settings())
    assert processed == 0


async def test_run_once_skips_a_review_that_already_has_a_google_reply(fake_google):
    """GMB-9K, full worker-level proof: a review whose SYNCED
    `google_reply_comment` is already populated never even becomes a
    scanner candidate — `processed` (the candidate count, per `run_once`'s
    own `return len(candidates)`) is 0, not merely "processed but held" —
    zero generation, zero writes, zero attempt rows, at the real
    production entry point the deployed worker actually calls."""
    from app.repositories.gmb_reply_generation_attempt_repository import (
        GmbReplyGenerationAttemptRepository,
    )

    location_id, account_id, review_id, resource = await _create_consented_location(
        star_rating=5, google_reply_comment="Already replied on Google directly."
    )
    try:
        processed = await reply_automation_worker.run_once(settings=get_settings())

        assert processed == 0
        assert fake_google.update_review_reply_calls == 0
        assert fake_google.get_review_calls == 0
        async with database.session_scope() as session:
            attempt = await GmbReplyGenerationAttemptRepository(session).get_current(review_id)
            assert attempt is None
    finally:
        await _cleanup(location_id, account_id)


async def test_run_once_skips_a_1_to_3_star_review_that_already_has_a_google_reply(fake_google):
    """The same GMB-9K rule applies identically to the 1-3★ suggestion
    path — no suggestion is generated for an already-replied review."""
    from app.repositories.gmb_reply_generation_attempt_repository import (
        GmbReplyGenerationAttemptRepository,
    )

    location_id, account_id, review_id, resource = await _create_consented_location(
        star_rating=2, google_reply_comment="Already replied on Google directly."
    )
    try:
        processed = await reply_automation_worker.run_once(settings=get_settings())

        assert processed == 0
        async with database.session_scope() as session:
            attempt = await GmbReplyGenerationAttemptRepository(session).get_current(review_id)
            assert attempt is None
    finally:
        await _cleanup(location_id, account_id)


async def test_run_once_generates_a_suggestion_for_a_1_to_3_star_review_but_never_publishes(fake_google):
    """GMB-9F FIX-1: a 1-3★ review IS selected and processed by the
    worker (unlike before this fix) — but produces a suggestion only,
    never a Google write."""
    from app.repositories.gmb_reply_generation_attempt_repository import (
        GmbReplyGenerationAttemptRepository,
    )

    location_id, account_id, review_id, resource = await _create_consented_location(star_rating=2)
    try:
        processed = await reply_automation_worker.run_once(settings=get_settings())

        assert processed == 1  # selected and processed
        assert fake_google.update_review_reply_calls == 0  # never published
        async with database.session_scope() as session:
            attempt = await GmbReplyGenerationAttemptRepository(session).get_current(review_id)
            assert attempt is not None
            assert attempt.origin == "AUTOMATION"
            assert attempt.workflow_status == "GENERATED"
            assert attempt.approved_by is None
    finally:
        await _cleanup(location_id, account_id)


async def test_run_once_is_idempotent_across_repeated_calls(fake_google):
    """Safe to run repeatedly — the SAME eligible review is never
    double-published on a second scan pass."""
    location_id, account_id, review_id, resource = await _create_consented_location()
    try:
        first = await reply_automation_worker.run_once(settings=get_settings())
        assert first == 1
        assert fake_google.update_review_reply_calls == 1

        second = await reply_automation_worker.run_once(settings=get_settings())

        assert second == 0  # already PUBLISHED — no longer a candidate
        assert fake_google.update_review_reply_calls == 1  # no second write
    finally:
        await _cleanup(location_id, account_id)


async def test_run_once_processes_multiple_locations_independently(fake_google):
    loc_a = await _create_consented_location(comment="First location's own great review!")
    loc_b = await _create_consented_location(comment="Second location's own great review!")
    try:
        processed = await reply_automation_worker.run_once(settings=get_settings())

        assert processed == 2
        assert fake_google.update_review_reply_calls == 2
    finally:
        await _cleanup(loc_a[0], loc_a[1])
        await _cleanup(loc_b[0], loc_b[1])


async def test_per_location_cap_bounds_one_cycle(fake_google):
    # `run_once(settings=...)` takes an explicit override — a plain
    # `model_copy` is a cleaner way to exercise a non-default cap than
    # monkeypatching the (lru_cache'd, shared) global `Settings` instance.
    settings = get_settings().model_copy(update={"gmb_reply_automation_per_location_max_per_cycle": 1})

    google_location_resource = f"accounts/1/locations/{uuid.uuid4().hex[:8]}"
    async with database.session_scope() as session:
        account_repo = GmbAccountRepository(session)
        location_repo = GmbLocationRepository(session)
        account = await account_repo.upsert_by_google_user_id(
            user_id=uuid.uuid4(), google_user_id=f"google-{uuid.uuid4().hex[:8]}",
            access_token="fake-token", refresh_token="fake-refresh", token_expires_at=None, scope=None, email=None,
        )
        now = datetime.now(timezone.utc)
        location = await location_repo.upsert(
            gmb_account_id=account.id, google_account_resource="accounts/1",
            google_location_resource=google_location_resource, display_name="Multi-review Location",
            address=None, is_verified=None, synced_at=now, content_expires_at=now + timedelta(days=30),
        )
        await location_repo.set_enabled(location, enabled=True)
        await AutomationSettingsRepository(session).set_reply_mode(location.id, "AUTO_4_5")
        await GmbReplyAutomationConsentRepository(session).create(
            gmb_location_id=location.id, granted_by_user_id=uuid.uuid4(), mode="AUTO_4_5", min_rating=4,
            consent_text_version="test-version", effective_from=now, granted_at=now,
        )
        for i in range(3):
            await GmbReviewRepository(session).upsert_from_google(
                gmb_location_id=location.id, google_review_id=f"rev-{i}",
                google_review_resource=f"{google_location_resource}/reviews/rev-{i}",
                reviewer_display_name="Reviewer", reviewer_profile_photo_url=None, reviewer_anonymous=False,
                star_rating=5, comment=f"Great experience number {i}, would come back!",
                google_create_time=now, google_update_time=now, google_reply_comment=None,
                google_reply_update_time=None, google_reply_state=None, google_policy_violation=None,
                google_review_reply_url=None, last_synced_at=now, content_retention_expires_at=now + timedelta(days=30),
            )
        location_id, account_id = location.id, account.id
    try:
        processed = await reply_automation_worker.run_once(settings=settings)
        assert processed == 1  # bounded to the per-location cap, not all 3
    finally:
        await _cleanup(location_id, account_id)
