"""GMB-12I-1: `GmbPostPublicationVerificationService` — owner-triggered
resolution of a PUBLISH_UNKNOWN post. Real migrated schema (rollback
`db_session`), real Redis lock, `FakeGoogleBusinessProfileClient`.
A real PUBLISH_UNKNOWN post is produced by the existing publish path (a create
timeout), so the marker semantics are exactly production's."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update

from app.core.config import get_settings
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.gmb_post_google_action import GmbPostGoogleActionRecord
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.services.gmb_post_publication_verification import (
    GmbPostPublicationVerificationService,
    parse_google_time,
)
from app.services.google_client import (
    GoogleAuthExpiredError,
    GooglePermissionDeniedError,
    GoogleResourceNotFoundError,
)
from sendlo_shared.exceptions import ConflictException, ExternalServiceException, NotFoundException, ValidationException
from sendlo_shared.utils import utcnow
from tests.test_gmb_post_publishing_service import _publish_unknown_post, _published_post

pytestmark = pytest.mark.asyncio


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "123Z"  # nanosecond-style precision


async def _reload(db, post_id):
    return await db.scalar(select(GmbPostGenerationAttempt).where(GmbPostGenerationAttempt.id == post_id)
                           .execution_options(populate_existing=True))


async def _audit(db, post_id):
    R = GmbPostGoogleActionRecord
    rows = await db.scalars(select(R).where(R.post_id == post_id).order_by(R.created_at, R.id))
    return [(r.action, r.outcome, r.reason) for r in rows]


async def _unknown(db, *, age=timedelta(minutes=10), **post_over):
    """A real PUBLISH_UNKNOWN post whose create attempt happened `age` ago."""
    owner = uuid.uuid4()
    pub, post, client = await _publish_unknown_post(db, owner)
    marker = utcnow() - age
    post.google_create_started_at = marker
    for k, v in post_over.items():
        setattr(post, k, v)
    await db.commit()
    loc = await GmbLocationRepository(db).get_by_id(post.gmb_location_id)
    verifier = GmbPostPublicationVerificationService(db=db, settings=get_settings(), publishing=pub, google_client=client)
    return owner, post, client, verifier, loc.google_location_resource, marker


def _cand(post, loc_res, marker, *, n=1, offset=timedelta(seconds=30), **over) -> dict:
    c = {
        "name": f"{loc_res}/localPosts/cand-{n}", "summary": post.approved_body, "createTime": _iso(marker + offset),
        "state": "LIVE", "topicType": "STANDARD",
    }
    c.update(over)
    return {k: v for k, v in c.items() if v is not None}


def _serve(client, loc_res, *pages, get: dict | list | None = None):
    client.list_local_posts_queue[loc_res] = list(pages)
    if isinstance(get, dict):
        client.get_local_post_queue[get["name"]] = [dict(get)]
    elif isinstance(get, list):
        client.get_local_post_queue[get[0]] = get[1:]


# ======================================================================
# exactly one match
# ======================================================================
async def test_exactly_one_match_links_and_publishes_without_any_write_to_google(db_session):
    owner, post, client, verifier, loc_res, marker = await _unknown(db_session)
    c = _cand(post, loc_res, marker)
    _serve(client, loc_res, ([c], None), get=c)
    creates = client.create_local_post_calls

    result = await verifier.verify_publication(user_id=owner, post_id=post.id)

    assert result.outcome == "FOUND_LINKED" and result.reason is None
    row = await _reload(db_session, post.id)
    created = parse_google_time(c["createTime"])
    assert row.workflow_status == "PUBLISHED"
    assert row.google_post_resource_id == c["name"]
    assert row.google_post_content_expires_at == created + timedelta(days=30)  # createTime + 30d, not now + 30d
    assert row.published_at == created
    assert row.google_create_started_at is None and row.publish_error is None
    assert row.google_media_status == "TEXT_ONLY_NO_IMAGE"
    assert row.approved_body == post.approved_body  # snapshot preserved
    assert client.create_local_post_calls == creates
    assert client.patch_local_post_call_log == [] and client.delete_local_post_call_log == []
    assert await _audit(db_session, post.id) == [
        ("VERIFY_PUBLICATION", "REQUESTED", None), ("VERIFY_PUBLICATION", "SUCCEEDED", "FOUND_LINKED"),
    ]
    linked = (await db_session.scalars(select(GmbPostGoogleActionRecord.google_post_resource_id)
                                       .where(GmbPostGoogleActionRecord.post_id == post.id))).all()
    assert c["name"] in linked  # the id only on the linking row


async def test_found_but_older_than_retention_is_published_without_keeping_the_id(db_session):
    owner, post, client, verifier, loc_res, marker = await _unknown(db_session, age=timedelta(days=40))
    c = _cand(post, loc_res, marker)
    _serve(client, loc_res, ([c], None), get=c)
    result = await verifier.verify_publication(user_id=owner, post_id=post.id)
    assert result.outcome == "FOUND_EXPIRED"
    row = await _reload(db_session, post.id)
    assert row.workflow_status == "PUBLISHED" and row.google_post_resource_id is None
    assert row.google_post_content_expires_at is None
    ids = (await db_session.scalars(select(GmbPostGoogleActionRecord.google_post_resource_id)
                                    .where(GmbPostGoogleActionRecord.post_id == post.id))).all()
    assert set(ids) == {None}


async def test_image_post_found_with_its_photo_records_attached(db_session):
    owner, post, client, verifier, loc_res, marker = await _unknown(db_session, image_status="SUCCEEDED")
    c = _cand(post, loc_res, marker, media=[{"mediaFormat": "PHOTO", "googleUrl": "https://lh3.example/x"}])
    _serve(client, loc_res, ([c], None), get=c)
    assert (await verifier.verify_publication(user_id=owner, post_id=post.id)).outcome == "FOUND_LINKED"
    assert (await _reload(db_session, post.id)).google_media_status == "ATTACHED"


async def test_approved_cta_must_match_exactly(db_session):
    owner, post, client, verifier, loc_res, marker = await _unknown(
        db_session, approved_cta_action_type="BOOK", approved_cta_url="https://example.com/book")
    good = _cand(post, loc_res, marker, n=1, callToAction={"actionType": "BOOK", "url": "https://example.com/book"})
    wrong = _cand(post, loc_res, marker, n=2, callToAction={"actionType": "BOOK", "url": "https://example.com/other"})
    _serve(client, loc_res, ([wrong, good], None), get=good)
    assert (await verifier.verify_publication(user_id=owner, post_id=post.id)).outcome == "FOUND_LINKED"
    assert (await _reload(db_session, post.id)).google_post_resource_id == good["name"]


async def test_window_edges_are_inclusive(db_session):
    owner, post, client, verifier, loc_res, marker = await _unknown(db_session)
    edge = _cand(post, loc_res, marker, offset=timedelta(seconds=300))  # marker + after, exactly
    _serve(client, loc_res, ([edge], None), get=edge)
    assert (await verifier.verify_publication(user_id=owner, post_id=post.id)).outcome == "FOUND_LINKED"


async def test_pagination_finds_a_match_on_a_later_page(db_session):
    owner, post, client, verifier, loc_res, marker = await _unknown(db_session)
    other = _cand(post, loc_res, marker, n=9, summary="unrelated text")
    c = _cand(post, loc_res, marker)
    _serve(client, loc_res, ([other], "page-2"), ([c], None), get=c)
    assert (await verifier.verify_publication(user_id=owner, post_id=post.id)).outcome == "FOUND_LINKED"
    assert [t for _l, _s, t in client.list_local_posts_call_log] == [None, "page-2"]


async def test_a_rejected_list_token_is_refreshed_once(db_session):
    owner, post, client, verifier, loc_res, marker = await _unknown(db_session)
    c = _cand(post, loc_res, marker)
    _serve(client, loc_res, GoogleAuthExpiredError("401"), ([c], None), get=c)
    assert (await verifier.verify_publication(user_id=owner, post_id=post.id)).outcome == "FOUND_LINKED"


# ======================================================================
# the predicate: every exclusion leaves zero candidates
# ======================================================================
@pytest.mark.parametrize("label,over", [
    ("trailing space (no normalisation)", lambda p: {"summary": p.approved_body + " "}),
    ("different case", lambda p: {"summary": p.approved_body.upper()}),
    ("prefix only (no similarity)", lambda p: {"summary": p.approved_body[:-5]}),
    ("EVENT topic", lambda p: {"topicType": "EVENT"}),
    ("REJECTED state", lambda p: {"state": "REJECTED"}),
    ("unspecified state", lambda p: {"state": "LOCAL_POST_STATE_UNSPECIFIED"}),
    ("unparseable createTime", lambda p: {"createTime": "yesterday"}),
    ("missing createTime", lambda p: {"createTime": None}),
    ("CTA present but none approved", lambda p: {"callToAction": {"actionType": "CALL"}}),
    ("media on a post without an image", lambda p: {"media": [{"mediaFormat": "PHOTO"}]}),
])
async def test_predicate_exclusions(db_session, label, over):
    owner, post, client, verifier, loc_res, marker = await _unknown(db_session)
    _serve(client, loc_res, ([_cand(post, loc_res, marker, **over(post))], None))
    result = await verifier.verify_publication(user_id=owner, post_id=post.id)
    assert result.outcome == "NOT_FOUND", label
    assert client.get_local_post_calls == 0


@pytest.mark.parametrize("offset", [timedelta(seconds=-121), timedelta(seconds=301), timedelta(days=-1)])
async def test_outside_the_time_window_is_excluded(db_session, offset):
    owner, post, client, verifier, loc_res, marker = await _unknown(db_session)
    _serve(client, loc_res, ([_cand(post, loc_res, marker, offset=offset)], None))
    assert (await verifier.verify_publication(user_id=owner, post_id=post.id)).outcome == "NOT_FOUND"


async def test_a_post_of_another_location_is_excluded(db_session):
    owner, post, client, verifier, loc_res, marker = await _unknown(db_session)
    foreign = _cand(post, loc_res, marker, name="accounts/9/locations/9/localPosts/x")
    _serve(client, loc_res, ([foreign], None))
    assert (await verifier.verify_publication(user_id=owner, post_id=post.id)).outcome == "NOT_FOUND"


async def test_media_with_two_items_or_a_video_is_excluded_even_for_an_image_post(db_session):
    owner, post, client, verifier, loc_res, marker = await _unknown(db_session, image_status="SUCCEEDED")
    two = _cand(post, loc_res, marker, n=1, media=[{"mediaFormat": "PHOTO"}, {"mediaFormat": "PHOTO"}])
    video = _cand(post, loc_res, marker, n=2, media=[{"mediaFormat": "VIDEO"}])
    _serve(client, loc_res, ([two, video], None))
    assert (await verifier.verify_publication(user_id=owner, post_id=post.id)).outcome == "NOT_FOUND"


async def test_a_resource_already_linked_to_another_post_is_excluded(db_session):
    owner, post, client, verifier, loc_res, marker = await _unknown(db_session)
    c = _cand(post, loc_res, marker)
    _o, other, _c = await _published_post(db_session, uuid.uuid4())
    other.google_post_resource_id = c["name"]
    await db_session.commit()
    _serve(client, loc_res, ([c], None))
    assert (await verifier.verify_publication(user_id=owner, post_id=post.id)).outcome == "NOT_FOUND"


# ======================================================================
# zero / multiple / errors
# ======================================================================
async def test_zero_candidates_is_not_found_and_changes_nothing(db_session):
    owner, post, client, verifier, loc_res, marker = await _unknown(db_session)
    _serve(client, loc_res, ([], None))
    result = await verifier.verify_publication(user_id=owner, post_id=post.id)
    assert result.outcome == "NOT_FOUND"
    row = await _reload(db_session, post.id)
    assert row.workflow_status == "PUBLISH_UNKNOWN" and row.google_create_started_at == marker
    assert row.google_post_resource_id is None
    assert (await _audit(db_session, post.id))[-1] == ("VERIFY_PUBLICATION", "SUCCEEDED", "NOT_FOUND")


@pytest.mark.parametrize("order", ["first-second", "second-first"])
async def test_two_matches_are_ambiguous_whatever_the_order(db_session, order):
    owner, post, client, verifier, loc_res, marker = await _unknown(db_session)
    a = _cand(post, loc_res, marker, n=1, offset=timedelta(seconds=10))
    b = _cand(post, loc_res, marker, n=2, offset=timedelta(seconds=20))
    _serve(client, loc_res, ([a, b] if order == "first-second" else [b, a], None))
    result = await verifier.verify_publication(user_id=owner, post_id=post.id)
    assert result.outcome == "AMBIGUOUS"
    row = await _reload(db_session, post.id)
    assert row.workflow_status == "PUBLISH_UNKNOWN" and row.google_post_resource_id is None
    assert client.get_local_post_calls == 0


@pytest.mark.parametrize(("error", "reason"), [
    (GooglePermissionDeniedError("denied"), "GOOGLE_PERMISSION_DENIED"),
    (ExternalServiceException("timed out"), "GOOGLE_UNAVAILABLE"),
])
async def test_list_errors_fail_safely(db_session, error, reason):
    owner, post, client, verifier, loc_res, marker = await _unknown(db_session)
    _serve(client, loc_res, error)
    result = await verifier.verify_publication(user_id=owner, post_id=post.id)
    assert (result.outcome, result.reason) == ("FAILED", reason)
    row = await _reload(db_session, post.id)
    assert row.workflow_status == "PUBLISH_UNKNOWN" and row.google_create_started_at == marker
    assert (await _audit(db_session, post.id))[-1] == ("VERIFY_PUBLICATION", "FAILED", reason)


async def test_get_404_or_a_changed_resource_fails_safely(db_session):
    owner, post, client, verifier, loc_res, marker = await _unknown(db_session)
    c = _cand(post, loc_res, marker)
    _serve(client, loc_res, ([c], None), get=[c["name"], GoogleResourceNotFoundError("gone")])
    assert (await verifier.verify_publication(user_id=owner, post_id=post.id)).reason == "GOOGLE_POST_NOT_FOUND"
    _serve(client, loc_res, ([c], None), get={**c, "summary": "edited on Google"})
    assert (await verifier.verify_publication(user_id=owner, post_id=post.id)).reason == "GOOGLE_RESPONSE_MISMATCH"
    assert (await _reload(db_session, post.id)).workflow_status == "PUBLISH_UNKNOWN"


async def test_a_bounded_scan_that_does_not_finish_never_concludes(db_session):
    owner, post, client, verifier, loc_res, marker = await _unknown(db_session)
    max_pages = get_settings().gmb_post_verify_max_pages
    _serve(client, loc_res, *[([], f"p{i}") for i in range(max_pages)])
    result = await verifier.verify_publication(user_id=owner, post_id=post.id)
    assert (result.outcome, result.reason) == ("FAILED", "LIST_INCOMPLETE")
    assert len(client.list_local_posts_call_log) == max_pages


# ======================================================================
# preconditions / ownership
# ======================================================================
async def test_preconditions(db_session):
    owner, post, client, verifier, loc_res, marker = await _unknown(db_session, age=timedelta(minutes=2))
    with pytest.raises(ConflictException) as info:
        await verifier.verify_publication(user_id=owner, post_id=post.id)
    assert info.value.errors[0]["reason"] == "TOO_EARLY"
    with pytest.raises(NotFoundException):
        await verifier.verify_publication(user_id=uuid.uuid4(), post_id=post.id)
    post.google_create_started_at = None
    await db_session.commit()
    with pytest.raises(ConflictException) as info:
        await verifier.verify_publication(user_id=owner, post_id=post.id)
    assert info.value.errors[0]["reason"] == "NO_PUBLISH_ATTEMPT_TIME"
    assert client.list_local_posts_call_log == [] and await _audit(db_session, post.id) == []


async def test_only_publish_unknown_can_be_checked(db_session):
    owner = uuid.uuid4()
    pub, post, client = await _published_post(db_session, owner)
    verifier = GmbPostPublicationVerificationService(db=db_session, settings=get_settings(), publishing=pub, google_client=client)
    with pytest.raises(ConflictException) as info:
        await verifier.verify_publication(user_id=owner, post_id=post.id)
    assert info.value.errors[0]["reason"] == "NOT_PUBLISH_UNKNOWN"


# ======================================================================
# races
# ======================================================================
async def test_a_held_post_lock_refuses_verification_and_publish_alike(db_session):
    owner, post, client, verifier, loc_res, marker = await _unknown(db_session)
    redis = verifier._pub._redis
    assert await redis.acquire_idempotency_lock(f"gmb-post-publish:{post.id}", ttl_seconds=30)
    try:
        with pytest.raises(ConflictException):
            await verifier.verify_publication(user_id=owner, post_id=post.id)
        with pytest.raises(ConflictException):
            await verifier._pub.publish(user_id=owner, post_id=post.id)
        with pytest.raises(ConflictException):
            await verifier._pub.edit(user_id=owner, post_id=post.id, title=None, body="Owner text body here.", cta_text=None)
    finally:
        await redis.release_idempotency_lock(f"gmb-post-publish:{post.id}")
    assert client.list_local_posts_call_log == []


async def test_state_changed_before_linking_is_never_overwritten(db_session, monkeypatch):
    owner, post, client, verifier, loc_res, marker = await _unknown(db_session)
    pid = post.id  # the service's rollback expires `post`
    c = _cand(post, loc_res, marker)
    _serve(client, loc_res, ([c], None))

    async def edited_meanwhile(account, name):
        await db_session.execute(update(GmbPostGenerationAttempt).where(GmbPostGenerationAttempt.id == pid)
                                 .values(workflow_status="EDITED"))
        await db_session.commit()
        return dict(c)

    monkeypatch.setattr(verifier._pub, "_fetch_local_post_with_retry", edited_meanwhile)
    result = await verifier.verify_publication(user_id=owner, post_id=pid)
    assert (result.outcome, result.reason) == ("FAILED", "STATE_CHANGED")
    row = await _reload(db_session, pid)
    assert row.workflow_status == "EDITED" and row.google_post_resource_id is None


async def test_resource_linked_elsewhere_at_link_time_is_ambiguous(db_session, monkeypatch):
    owner, post, client, verifier, loc_res, marker = await _unknown(db_session)
    pid = post.id  # the service's rollback expires `post`
    c = _cand(post, loc_res, marker)
    _serve(client, loc_res, ([c], None))
    _o, other, _cl = await _published_post(db_session, uuid.uuid4())
    other_id = other.id

    async def linked_meanwhile(account, name):
        await db_session.execute(update(GmbPostGenerationAttempt).where(GmbPostGenerationAttempt.id == other_id)
                                 .values(google_post_resource_id=name))
        await db_session.commit()
        return dict(c)

    monkeypatch.setattr(verifier._pub, "_fetch_local_post_with_retry", linked_meanwhile)
    assert (await verifier.verify_publication(user_id=owner, post_id=pid)).outcome == "AMBIGUOUS"
    row = await _reload(db_session, pid)
    assert row.workflow_status == "PUBLISH_UNKNOWN" and row.google_post_resource_id is None


# ======================================================================
# mark not published
# ======================================================================
async def test_mark_not_published_requires_a_recent_not_found_and_explicit_confirmation(db_session):
    owner, post, client, verifier, loc_res, marker = await _unknown(db_session)
    with pytest.raises(ConflictException) as info:  # no check at all
        await verifier.mark_not_published(user_id=owner, post_id=post.id, confirm=True)
    assert info.value.errors[0]["reason"] == "NO_RECENT_NOT_FOUND"

    _serve(client, loc_res, ([], None))
    await verifier.verify_publication(user_id=owner, post_id=post.id)
    with pytest.raises(ValidationException) as info:
        await verifier.mark_not_published(user_id=owner, post_id=post.id, confirm=False)
    assert info.value.errors[0]["reason"] == "CONFIRMATION_REQUIRED"

    row = await verifier.mark_not_published(user_id=owner, post_id=post.id, confirm=True)
    assert row.workflow_status == "PUBLISH_FAILED" and row.google_create_started_at is None
    assert "marked as not published" in row.publish_error
    assert (await _audit(db_session, post.id))[-1] == ("MARK_NOT_PUBLISHED", "SUCCEEDED", "OWNER_CONFIRMED")

    # ...and the EXISTING retry path now creates exactly once.
    creates = client.create_local_post_calls
    published = await verifier._pub.publish(user_id=owner, post_id=post.id)
    assert published.workflow_status == "PUBLISHED" and client.create_local_post_calls == creates + 1


async def test_a_stale_not_found_is_rejected(db_session):
    owner, post, client, verifier, loc_res, marker = await _unknown(db_session)
    _serve(client, loc_res, ([], None))
    await verifier.verify_publication(user_id=owner, post_id=post.id)
    await db_session.execute(update(GmbPostGoogleActionRecord).where(GmbPostGoogleActionRecord.post_id == post.id)
                             .values(created_at=utcnow() - timedelta(minutes=11)))
    await db_session.commit()
    with pytest.raises(ConflictException) as info:
        await verifier.mark_not_published(user_id=owner, post_id=post.id, confirm=True)
    assert info.value.errors[0]["reason"] == "NO_RECENT_NOT_FOUND"


async def test_a_later_non_not_found_check_withdraws_the_option(db_session):
    owner, post, client, verifier, loc_res, marker = await _unknown(db_session)
    _serve(client, loc_res, ([], None))
    await verifier.verify_publication(user_id=owner, post_id=post.id)
    a, b = _cand(post, loc_res, marker, n=1), _cand(post, loc_res, marker, n=2)
    _serve(client, loc_res, ([a, b], None))
    assert (await verifier.verify_publication(user_id=owner, post_id=post.id)).outcome == "AMBIGUOUS"
    with pytest.raises(ConflictException):
        await verifier.mark_not_published(user_id=owner, post_id=post.id, confirm=True)


async def test_verification_never_creates_on_any_path(db_session):
    owner, post, client, verifier, loc_res, marker = await _unknown(db_session)
    creates = client.create_local_post_calls
    for pages in (([], None), GooglePermissionDeniedError("x")):
        _serve(client, loc_res, pages)
        await verifier.verify_publication(user_id=owner, post_id=post.id)
    assert client.create_local_post_calls == creates


def test_parse_google_time():
    assert parse_google_time("2026-10-04T16:49:53.123456789Z") == datetime(2026, 10, 4, 16, 49, 53, 123456, tzinfo=timezone.utc)
    assert parse_google_time("2026-10-04T16:49:53Z") == datetime(2026, 10, 4, 16, 49, 53, tzinfo=timezone.utc)
    assert parse_google_time("2026-10-04T18:49:53+02:00") == datetime(2026, 10, 4, 16, 49, 53, tzinfo=timezone.utc)
    for bad in ("", None, "yesterday", "2026-10-04T16:49:53"):  # naive times are rejected too
        assert parse_google_time(bad) is None
