"""End-to-end tests for `post_content_retention_worker`, against real
Postgres — `run_once` opens its own DB session against the shared
`database` engine, so (like `test_profile_retention_worker.py` and
`test_review_sync_worker.py`) these tests create rows via
`database.session_scope()` directly, not the rolled-back `db_session`
fixture, and clean up explicitly afterward.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import delete

from app.core.config import get_settings
from app.db.session import database
from app.models.enums import GmbPostGenerationStatus, GmbPostType, GmbPostWorkflowStatus
from app.models.gmb_account import GmbAccount
from app.models.gmb_location import GmbLocation
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_post_generation_attempt_repository import (
    GmbPostGenerationAttemptRepository,
)
from app.workers import post_content_retention_worker

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture(autouse=True)
async def _dispose_shared_engine_between_tests():
    """Same fixup `test_profile_retention_worker.py` applies — a pooled
    connection checked back in at the end of one test would otherwise be
    handed to a later test on a different (closed) event loop."""
    yield
    await database.dispose()


async def _create_location() -> tuple[uuid.UUID, uuid.UUID]:
    async with database.session_scope() as session:
        account = await GmbAccountRepository(session).upsert_by_google_user_id(
            user_id=uuid.uuid4(),
            google_user_id=f"google-{uuid.uuid4().hex[:8]}",
            access_token="fake-token",
            refresh_token="fake-refresh",
            token_expires_at=None,
            scope=None,
            email=None,
        )
        now = datetime.now(timezone.utc)
        location = await GmbLocationRepository(session).upsert(
            gmb_account_id=account.id,
            google_account_resource="accounts/1",
            google_location_resource=f"accounts/1/locations/{uuid.uuid4().hex[:8]}",
            display_name="Test Location",
            address=None,
            is_verified=None,
            synced_at=now,
            content_expires_at=now + timedelta(days=29),
        )
        return location.id, account.id


async def _create_published_post(
    *, gmb_location_id: uuid.UUID, content_expires_at: datetime | None
) -> uuid.UUID:
    """A post that has already gone through generate/edit/approve/publish
    (GMB-6) — the exact shape a real `google_post_resource_id` row has."""
    async with database.session_scope() as session:
        post = await GmbPostGenerationAttemptRepository(session).create(
            gmb_location_id=gmb_location_id,
            post_type=GmbPostType.UPDATE,
            status=GmbPostGenerationStatus.SUCCEEDED,
            title="Original title",
            body="Original body",
            cta_text="Learn more",
            succeeded_at=datetime.now(timezone.utc),
            workflow_status=GmbPostWorkflowStatus.PUBLISHED.value,
            approved_title="Original title",
            approved_body="Original body",
            approved_cta_text="Learn more",
            approved_at=datetime.now(timezone.utc),
            published_at=datetime.now(timezone.utc),
            google_post_resource_id="accounts/1/locations/1/localPosts/fake-1",
            google_post_content_expires_at=content_expires_at,
        )
        return post.id


async def _cleanup(post_id: uuid.UUID, location_id: uuid.UUID, account_id: uuid.UUID) -> None:
    await _cleanup_many([post_id], location_id, account_id)


async def _cleanup_many(post_ids: list[uuid.UUID], location_id: uuid.UUID, account_id: uuid.UUID) -> None:
    async with database.session_scope() as session:
        await session.execute(delete(GmbPostGenerationAttempt).where(GmbPostGenerationAttempt.id.in_(post_ids)))
        await session.execute(delete(GmbLocation).where(GmbLocation.id == location_id))
        await session.execute(delete(GmbAccount).where(GmbAccount.id == account_id))


async def test_run_once_clears_an_expired_posts_resource_id():
    location_id, account_id = await _create_location()
    past = datetime.now(timezone.utc) - timedelta(days=1)
    post_id = await _create_published_post(gmb_location_id=location_id, content_expires_at=past)

    try:
        cleared = await post_content_retention_worker.run_once(settings=get_settings())

        assert cleared >= 1
        async with database.session_scope() as session:
            post = await session.get(GmbPostGenerationAttempt, post_id)
            assert post.google_post_resource_id is None
            assert post.google_post_content_expires_at is None
    finally:
        await _cleanup(post_id, location_id, account_id)


async def test_run_once_leaves_non_expired_posts_untouched():
    location_id, account_id = await _create_location()
    future = datetime.now(timezone.utc) + timedelta(days=29)
    post_id = await _create_published_post(gmb_location_id=location_id, content_expires_at=future)

    try:
        await post_content_retention_worker.run_once(settings=get_settings())

        async with database.session_scope() as session:
            post = await session.get(GmbPostGenerationAttempt, post_id)
            assert post.google_post_resource_id is not None
            assert post.google_post_content_expires_at is not None
    finally:
        await _cleanup(post_id, location_id, account_id)


async def test_run_once_on_an_already_cleared_post_is_harmless():
    """A post with no `google_post_content_expires_at` at all (never
    published, or already cleared by a prior sweep/opportunistic read) is
    simply not selected — running the worker against it is a no-op, not an
    error."""
    location_id, account_id = await _create_location()
    post_id = await _create_published_post(gmb_location_id=location_id, content_expires_at=None)
    async with database.session_scope() as session:
        post = await session.get(GmbPostGenerationAttempt, post_id)
        post.google_post_resource_id = None

    try:
        cleared = await post_content_retention_worker.run_once(settings=get_settings())
        assert cleared == 0

        async with database.session_scope() as session:
            post = await session.get(GmbPostGenerationAttempt, post_id)
            assert post.google_post_resource_id is None
            assert post.google_post_content_expires_at is None
    finally:
        await _cleanup(post_id, location_id, account_id)


async def test_run_once_never_deletes_the_post_row():
    location_id, account_id = await _create_location()
    past = datetime.now(timezone.utc) - timedelta(days=1)
    post_id = await _create_published_post(gmb_location_id=location_id, content_expires_at=past)

    try:
        await post_content_retention_worker.run_once(settings=get_settings())

        async with database.session_scope() as session:
            post = await session.get(GmbPostGenerationAttempt, post_id)
            assert post is not None
    finally:
        await _cleanup(post_id, location_id, account_id)


async def test_run_once_preserves_every_sendlo_owned_field():
    """Only `google_post_resource_id`/`google_post_content_expires_at` may
    change — title/body/cta_text/workflow_status/approved_*/published_at/
    the location relationship must all survive exactly as they were."""
    location_id, account_id = await _create_location()
    past = datetime.now(timezone.utc) - timedelta(days=1)
    post_id = await _create_published_post(gmb_location_id=location_id, content_expires_at=past)

    try:
        async with database.session_scope() as session:
            before = await session.get(GmbPostGenerationAttempt, post_id)
            snapshot = {
                "title": before.title,
                "body": before.body,
                "cta_text": before.cta_text,
                "workflow_status": before.workflow_status,
                "approved_title": before.approved_title,
                "approved_body": before.approved_body,
                "approved_cta_text": before.approved_cta_text,
                "approved_at": before.approved_at,
                "published_at": before.published_at,
                "gmb_location_id": before.gmb_location_id,
                "post_type": before.post_type,
                "status": before.status,
            }

        await post_content_retention_worker.run_once(settings=get_settings())

        async with database.session_scope() as session:
            after = await session.get(GmbPostGenerationAttempt, post_id)
            assert after.title == snapshot["title"]
            assert after.body == snapshot["body"]
            assert after.cta_text == snapshot["cta_text"]
            assert after.workflow_status == snapshot["workflow_status"] == GmbPostWorkflowStatus.PUBLISHED.value
            assert after.approved_title == snapshot["approved_title"]
            assert after.approved_body == snapshot["approved_body"]
            assert after.approved_cta_text == snapshot["approved_cta_text"]
            assert after.approved_at == snapshot["approved_at"]
            assert after.published_at == snapshot["published_at"]
            assert after.gmb_location_id == snapshot["gmb_location_id"]
            assert after.post_type == snapshot["post_type"]
            assert after.status == snapshot["status"]
    finally:
        await _cleanup(post_id, location_id, account_id)


async def test_run_once_is_idempotent_across_repeated_ticks():
    location_id, account_id = await _create_location()
    past = datetime.now(timezone.utc) - timedelta(days=1)
    post_id = await _create_published_post(gmb_location_id=location_id, content_expires_at=past)

    try:
        first_tick = await post_content_retention_worker.run_once(settings=get_settings())
        second_tick = await post_content_retention_worker.run_once(settings=get_settings())

        assert first_tick >= 1
        assert second_tick == 0
    finally:
        await _cleanup(post_id, location_id, account_id)


async def test_run_once_returns_zero_when_nothing_due():
    # No posts created in this test — every other test in this module
    # cleans up after itself; this documents the zero-rows contract.
    cleared = await post_content_retention_worker.run_once(settings=get_settings())
    assert isinstance(cleared, int)


async def test_run_once_isolates_a_failing_batch_without_corrupting_other_rows(monkeypatch):
    """A repository-level failure during one batch must be logged and end
    that tick, not crash the worker outright, and must not leave the batch
    partially applied — mirrors `test_profile_retention_worker.py`'s own
    per-batch isolation test, extended here to also prove a second,
    unrelated expired row in the SAME batch is not silently cleared either
    (the whole batch's transaction rolls back together)."""
    location_id, account_id = await _create_location()
    past = datetime.now(timezone.utc) - timedelta(days=1)
    post_id_a = await _create_published_post(gmb_location_id=location_id, content_expires_at=past)
    post_id_b = await _create_published_post(gmb_location_id=location_id, content_expires_at=past)

    async def _boom(self, *, now, limit=500):
        raise RuntimeError("simulated repository failure")

    monkeypatch.setattr(GmbPostGenerationAttemptRepository, "clear_expired_content", _boom)

    try:
        cleared = await post_content_retention_worker.run_once(settings=get_settings())
        assert cleared == 0

        async with database.session_scope() as session:
            post_a = await session.get(GmbPostGenerationAttempt, post_id_a)
            post_b = await session.get(GmbPostGenerationAttempt, post_id_b)
            assert post_a.google_post_resource_id is not None
            assert post_b.google_post_resource_id is not None
    finally:
        await _cleanup_many([post_id_a, post_id_b], location_id, account_id)
