"""GMB-12H-2 races — REAL concurrency: each contender runs in its own committed
session (same posture as `test_gmb_post_series_races.py`), so the outcome is
decided by Postgres row locks + the auto-approval CAS. Assertions are the
invariants: one winner, never an edited draft approved by the system."""

from __future__ import annotations

import asyncio
from datetime import date, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update

from app.core.redis import redis_client
from app.db.session import database
from app.models.automation_settings import GmbAutomationSettings
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.gmb_post_series import GmbPostSeriesOccurrence
from app.models.post_automation_consent import GmbPostAutomationConsent
from app.repositories.automation_settings_repository import AutomationSettingsRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.post_automation_consent_repository import GmbPostAutomationConsentRepository
from app.schemas.post_automation import POST_CONSENT_TEXT_VERSION
from app.services import post_auto_approval
from app.services.gmb_post_publishing_service import GmbPostPublishingService
from app.services.post_automation_service import PostAutomationService
from sendlo_shared.redis import RedisClient
from tests.conftest import safe_close_redis_client
from tests.series_test_utils import (
    DistinctTextGenerator,
    SeededLocation,
    cleanup,
    graph,
    insert_occurrence,
    insert_series,
    seed_location,
    series_settings,
)

pytestmark = pytest.mark.asyncio

ROUNDS = 5
TOMORROW = date.today() + timedelta(days=1)


def _on():
    return series_settings(gmb_post_auto_approval_enabled=True)


@pytest_asyncio.fixture
async def created():
    rows: list[SeededLocation] = []
    yield rows
    async with database.session_scope() as session:
        for loc in rows:
            await session.execute(update(GmbPostGenerationAttempt)
                                  .where(GmbPostGenerationAttempt.gmb_location_id == loc.location_id)
                                  .values(automation_consent_id=None))
            await session.execute(delete(GmbPostAutomationConsent).where(GmbPostAutomationConsent.gmb_location_id == loc.location_id))
            await session.execute(delete(GmbAutomationSettings).where(GmbAutomationSettings.gmb_location_id == loc.location_id))
        await cleanup(session, *rows)
    await database.dispose()
    await safe_close_redis_client(redis_client)


async def _held_draft(created):
    """A committed AUTO series occurrence whose draft was HELD (flag off) — still
    GENERATED, ready for contenders."""
    async with database.session_scope() as session:
        loc = await seed_location(session)
        created.append(loc)
        await PostAutomationService(
            db=session, settings=_on(), location_repo=GmbLocationRepository(session),
            settings_repo=AutomationSettingsRepository(session), consent_repo=GmbPostAutomationConsentRepository(session),
        ).grant(user_id=loc.owner_id, location_id=loc.location_id, consent_text_version=POST_CONSENT_TEXT_VERSION)
        series = await insert_series(session, loc, start_date=TOMORROW, approval_mode="AUTO")
        occ = await insert_occurrence(session, series, TOMORROW)
        occ_id = occ.id
    async with database.session_scope() as session:
        svc = await graph(session, generator=DistinctTextGenerator(), settings=series_settings())
        assert await svc.run_generation(occ_id) == "generated"
    async with database.session_scope() as session:
        occ = await session.get(GmbPostSeriesOccurrence, occ_id)
        return loc, occ_id, occ.post_id


async def _gate(occ_id):
    async with database.session_scope() as session:
        svc = await graph(session, settings=_on())
        occ = await svc._series.get_occurrence(occ_id)
        series = await svc._series.get_series(occ.series_id)
        return await post_auto_approval.try_auto_approve(session, _on(), occurrence=occ, series=series, image_store=None)


async def _both(a, b):
    barrier = asyncio.Barrier(2)

    async def run(fn):
        await barrier.wait()
        return await fn()

    return await asyncio.gather(run(a), run(b), return_exceptions=True)


async def _post(post_id):
    async with database.session_scope() as session:
        return await session.scalar(select(GmbPostGenerationAttempt).where(GmbPostGenerationAttempt.id == post_id))


async def test_two_workers_never_both_auto_approve(created):
    for _ in range(ROUNDS):
        _loc, occ_id, post_id = await _held_draft(created)
        results = await _both(lambda: _gate(occ_id), lambda: _gate(occ_id))
        assert sorted(results) == ["approved", "not_eligible"], results
        post = await _post(post_id)
        assert post.workflow_status == "APPROVED" and post.approved_by == "AUTOMATION_RULE"


async def test_owner_edit_racing_auto_approval_never_yields_a_system_approved_edit(created):
    for _ in range(ROUNDS):
        loc, occ_id, post_id = await _held_draft(created)

        async def owner_edit():
            async with database.session_scope() as session:
                svc = await graph(session, settings=_on())
                pub = GmbPostPublishingService(
                    db=session, settings=_on(), redis_client=RedisClient(svc._settings.redis_url),
                    location_repo=svc._locations, context_repo=svc._contexts, account_repo=svc._accounts,
                    attempt_repo=svc._attempts, oauth_service=None, google_client=None, schedule_repo=svc._schedule_repo,
                )
                await pub.edit(user_id=loc.owner_id, post_id=post_id, title=None, body="The owner's own words for this week.", cta_text=None)
                return "edited"

        results = await _both(lambda: _gate(occ_id), owner_edit)
        assert "edited" in results, results
        post = await _post(post_id)
        assert post.edited_at is not None and post.workflow_status == "EDITED"
        # never an APPROVED-by-automation row carrying owner edits
        assert not (post.workflow_status == "APPROVED" and post.approved_by == "AUTOMATION_RULE")
        assert results[0] in ("approved", "not_eligible")
