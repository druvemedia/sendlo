"""Sendlo V1.1 — gmb-service account-deletion step under product decision D6 (access removed, history retained).

Real Postgres (`db_session`, rolled back) using the repo's own seeding
helpers (incl. the series↔occurrence FK cycle), REAL local MinIO for all
three buckets, and Google faked at the true boundary (revocation). Also
unit-tests `revoke_token_for_deletion`'s outcome classification against an
`httpx.MockTransport`."""

import uuid
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from app.core.config import get_settings
from app.models.gmb_account import GmbAccount
from app.models.gmb_location import GmbLocation
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.repositories.gmb_review_repository import GmbReviewRepository
from app.services.admin_purge_service import AdminPurgeService, CredentialsNotClearedException
from app.services.google_client import GoogleBusinessProfileClient
from app.services.image.image_storage import MinioPostImageStore
from app.services.image.photo_storage import LocationPhotoStore
from sendlo_shared.exceptions import ExternalServiceException
from tests.schedule_test_utils import seed_post
from tests.series_test_utils import insert_occurrence, insert_series, seed_location

pytestmark = pytest.mark.asyncio


class FakeGoogle:
    def __init__(self, outcome="revoked", fail=False):
        self.outcome, self.fail, self.tokens = outcome, fail, []

    async def revoke_token_for_deletion(self, *, token: str) -> str:
        self.tokens.append(token)
        if self.fail:
            raise ExternalServiceException("Google token revocation failed (status=503)")
        return self.outcome


def _stores():
    settings = get_settings()
    return MinioPostImageStore(settings), LocationPhotoStore(settings)


async def _seed_user(db_session, image_store, photo_store):
    """A user with: a published post + thumbnail, a review with a Google
    reply, a series with an occurrence (FK cycle), a photo and a logo."""
    seeded = await seed_post(db_session, store=image_store, with_image=True)
    post = await db_session.get(GmbPostGenerationAttempt, seeded.post_id)
    post.published_at = datetime.now(timezone.utc)
    location = await db_session.get(GmbLocation, seeded.location_id)
    now = datetime.now(timezone.utc)
    await GmbReviewRepository(db_session).upsert_from_google(
        gmb_location_id=location.id, google_review_id=f"r-{uuid.uuid4().hex[:8]}",
        google_review_resource=f"{location.google_location_resource}/reviews/x", reviewer_display_name="Priya S.",
        reviewer_profile_photo_url=None, reviewer_anonymous=False, star_rating=5, comment="great",
        google_create_time=now, google_update_time=now, google_reply_comment="thanks!", google_reply_update_time=None,
        google_reply_state=None, google_policy_violation=None, google_review_reply_url=None, last_synced_at=now,
        content_retention_expires_at=now + timedelta(days=30),
    )
    from tests.series_test_utils import SeededLocation

    loc = SeededLocation(seeded.owner_id, seeded.account_id, seeded.location_id, seeded.location_resource)
    series = await insert_series(db_session, loc)
    await insert_occurrence(db_session, series, date.today() + timedelta(days=1), post_id=post.id)
    await photo_store.store(key=photo_store.key_for(location.id, uuid.uuid4()), data=b"jpg")
    await image_store.upload_logo(key=image_store.logo_key_for(location.id), data=b"png")
    await db_session.flush()
    return seeded, image_store.key_for(post.id)


async def _count(db_session, model, **where) -> int:
    stmt = select(func.count()).select_from(model)
    for column, value in where.items():
        stmt = stmt.where(getattr(model, column) == value)
    return await db_session.scalar(stmt)


async def _cleanup_objects(seeded, thumb_key, image_store, photo_store):
    await photo_store.delete_location_prefix_strict(location_id=seeded.location_id)
    await image_store.delete_logos_for_location_strict(location_id=seeded.location_id)
    await image_store.delete_thumbnails_strict(keys=[thumb_key])


def _service(db_session, google):
    image_store, photo_store = _stores()
    return AdminPurgeService(session=db_session, google_client=google, post_image_store=image_store, photo_store=photo_store)


async def test_d6_revokes_and_destroys_access_but_retains_all_history_and_objects(db_session):
    from app.models.gmb_post_series import GmbPostSeries, GmbPostSeriesOccurrence
    from app.models.gmb_review import GmbReview

    image_store, photo_store = _stores()
    seeded, thumb_key = await _seed_user(db_session, image_store, photo_store)
    bystander = await seed_location(db_session)
    google = FakeGoogle()
    try:
        reviews_before = await _count(db_session, GmbReview, gmb_location_id=seeded.location_id)
        posts_before = await _count(db_session, GmbPostGenerationAttempt, gmb_location_id=seeded.location_id)
        result = await _service(db_session, google).purge_user(seeded.owner_id)

        assert google.tokens == ["fake-refresh"]  # the refresh token is what gets revoked
        assert result["google_token_revocation"]["revoked"] == 1
        account = await db_session.get(GmbAccount, seeded.account_id, populate_existing=True)
        assert account is not None and account.user_id == seeded.owner_id  # retained, never reassigned
        assert account.connected is False and account.refresh_token is None and not account.access_token
        assert account.email is None and account.scope is None
        assert account.google_user_id == f"deleted-account:{account.id}"
        # History retained: location, reviews, posts, series, objects.
        assert await _count(db_session, GmbLocation, id=seeded.location_id) == 1
        assert await _count(db_session, GmbReview, gmb_location_id=seeded.location_id) == reviews_before >= 1
        assert await _count(db_session, GmbPostGenerationAttempt, gmb_location_id=seeded.location_id) == posts_before
        assert await photo_store._storage.list_keys(prefix=f"{seeded.location_id}/") != []
        assert await image_store._logo_storage.list_keys(prefix=f"{seeded.location_id}/") != []
        assert result["retained"]["counts"]["gmb_reviews"] == reviews_before
        assert result["deleted"] == {
            "oauth_states": 0, "gmb_performance_daily": 0, "gmb_performance_keywords": 0, "gmb_performance_sync": 0,
            "gmb_event_outbox": 0}
        assert "D1" in result["retained"]["retention_period"]
        assert result["credentials_destroyed"] == 1  # counted from the rows read back (audit AD-08)
        # Stored files: nothing is deleted now, and the report says what the ordinary sweeps delete later.
        objects, settings = result["retained"]["objects"], get_settings()
        assert objects["logos"] == "retained"
        assert f"{settings.gmb_location_photo_local_retention_days} days after the photo was published" in objects["location_photos"]
        assert f"{settings.gmb_post_image_retention_days} days after it was generated" in objects["post_images"]
        # Future actions stopped.
        series = await db_session.scalar(
            select(GmbPostSeries).where(GmbPostSeries.gmb_location_id == seeded.location_id)
            .execution_options(populate_existing=True)
        )
        assert series.status == "CANCELLED" and result["future_actions_stopped"]["post_series_cancelled"] == 1
        occurrence = await db_session.scalar(
            select(GmbPostSeriesOccurrence).where(GmbPostSeriesOccurrence.series_id == series.id)
            .execution_options(populate_existing=True)
        )
        assert occurrence.status == "CANCELLED"
        # Google content is never claimed removed.
        assert result["left_on_google"]["published_posts"] == 1 and result["left_on_google"]["review_replies"] == 1
        assert "policy" in result["left_on_google"]["reason"]
        bystander_account = await db_session.get(GmbAccount, bystander.account_id, populate_existing=True)
        assert bystander_account.connected is True  # other user untouched

        again = await _service(db_session, google).purge_user(seeded.owner_id)  # idempotent
        assert again["google_token_revocation"] == {"revoked": 0, "already_invalid": 0, "no_token": 1}
        assert again["google_identity_detached"]["now"] == 0 and sum(again["future_actions_stopped"].values()) == 0
        assert google.tokens == ["fake-refresh"]
    finally:
        await _cleanup_objects(seeded, thumb_key, image_store, photo_store)


async def test_reconnecting_the_same_google_identity_creates_a_new_account_and_inherits_nothing(db_session):
    """A re-registered user (new Sendlo UUID, same person, same Google
    login) connects Google again: they must get a NEW account row, never the
    retained one with its locations, reviews and posts."""
    from app.repositories.gmb_account_repository import GmbAccountRepository

    image_store, photo_store = _stores()
    seeded, thumb_key = await _seed_user(db_session, image_store, photo_store)
    try:
        google_user_id = (await db_session.get(GmbAccount, seeded.account_id)).google_user_id
        await _service(db_session, FakeGoogle()).purge_user(seeded.owner_id)

        new_user = uuid.uuid4()
        fresh = await GmbAccountRepository(db_session).upsert_by_google_user_id(
            user_id=new_user, google_user_id=google_user_id, access_token="new", refresh_token="new-r",
            token_expires_at=None, scope=None, email=None,
        )
        assert fresh.id != seeded.account_id and fresh.user_id == new_user
        old = await db_session.get(GmbAccount, seeded.account_id, populate_existing=True)
        assert old.user_id == seeded.owner_id and old.connected is False
        assert await _count(db_session, GmbLocation, gmb_account_id=fresh.id) == 0  # nothing inherited
        assert await _count(db_session, GmbLocation, gmb_account_id=seeded.account_id) == 1  # history kept
    finally:
        await _cleanup_objects(seeded, thumb_key, image_store, photo_store)


async def test_revocation_failure_changes_nothing(db_session):
    image_store, photo_store = _stores()
    seeded, thumb_key = await _seed_user(db_session, image_store, photo_store)
    try:
        with pytest.raises(ExternalServiceException):
            await _service(db_session, FakeGoogle(fail=True)).purge_user(seeded.owner_id)
        account = await db_session.get(GmbAccount, seeded.account_id, populate_existing=True)
        assert account.connected is True and account.refresh_token == "fake-refresh"
    finally:
        await _cleanup_objects(seeded, thumb_key, image_store, photo_store)


async def test_credentials_that_are_still_stored_afterwards_fail_the_step(db_session):
    """Audit AD-08: the result comes from reading the row back. Here the database keeps the token (a trigger, created
    inside this rolled-back transaction) although the update itself succeeds."""
    account = await db_session.get(GmbAccount, (await seed_location(db_session)).account_id)
    account.refresh_token = "still-there"
    await db_session.flush()
    await db_session.execute(text(
        "CREATE FUNCTION pg_temp.keep_token() RETURNS trigger LANGUAGE plpgsql AS "
        "'BEGIN NEW.refresh_token := OLD.refresh_token; RETURN NEW; END'"))
    await db_session.execute(text(
        "CREATE TRIGGER keep_token BEFORE UPDATE ON gmb.gmb_accounts FOR EACH ROW EXECUTE FUNCTION pg_temp.keep_token()"))
    with pytest.raises(CredentialsNotClearedException) as failed:
        await AdminPurgeService(session=db_session, google_client=FakeGoogle()).purge_user(account.user_id)
    assert failed.value.error_code == "CREDENTIALS_NOT_CLEARED" and "still-there" not in str(failed.value)


async def test_already_invalid_token_is_an_acceptable_end_state(db_session):
    image_store, photo_store = _stores()
    seeded, thumb_key = await _seed_user(db_session, image_store, photo_store)
    try:
        result = await _service(db_session, FakeGoogle(outcome="already_invalid")).purge_user(seeded.owner_id)
        assert result["google_token_revocation"]["already_invalid"] == 1
        assert (await db_session.get(GmbAccount, seeded.account_id, populate_existing=True)).connected is False
    finally:
        await _cleanup_objects(seeded, thumb_key, image_store, photo_store)


# ---------------------------------------------------------------------------
# revoke_token_for_deletion classification (Google faked with MockTransport)
# ---------------------------------------------------------------------------
def _client(handler) -> GoogleBusinessProfileClient:
    return GoogleBusinessProfileClient(get_settings(), http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


@pytest.mark.parametrize(
    "response,expected",
    [
        (httpx.Response(200, json={}), "revoked"),
        (httpx.Response(400, json={"error": "invalid_token"}), "already_invalid"),
    ],
)
async def test_revoke_classifies_confirmed_outcomes(response, expected):
    seen = {}

    def handler(request: httpx.Request):
        seen["body"] = request.content.decode()
        seen["url"] = str(request.url)
        return response

    assert await _client(handler).revoke_token_for_deletion(token="secret-token") == expected
    assert "token=secret-token" in seen["body"] and "secret-token" not in seen["url"]  # body only, never the URL


@pytest.mark.parametrize(
    "response",
    [httpx.Response(400, json={"error": "invalid_request"}), httpx.Response(503), httpx.Response(400, text="not json")],
)
async def test_revoke_raises_on_anything_unconfirmed(response):
    with pytest.raises(ExternalServiceException):
        await _client(lambda request: response).revoke_token_for_deletion(token="t")


async def test_revoke_raises_on_network_failure():
    def handler(request):
        raise httpx.ConnectTimeout("timeout")

    with pytest.raises(ExternalServiceException):
        await _client(handler).revoke_token_for_deletion(token="t")


def test_route_requires_the_admin_service_credential():
    from app.main import app

    with TestClient(app) as client:
        assert client.delete(f"/api/v1/internal/users/{uuid.uuid4()}/purge").status_code == 401
