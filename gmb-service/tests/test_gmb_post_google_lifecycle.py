"""GMB-12H-1: `GmbPostPublishingService.google_update` / `google_unpublish`
— in-place update and delete of an already-published Local Post, addressed
only by its stored Google resource id. Real migrated schema (rollback
`db_session`), real Redis lock, `FakeGoogleBusinessProfileClient` for Google.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest

from app.models.enums import GmbPostType
from app.repositories.gmb_post_generation_attempt_repository import GmbPostGenerationAttemptRepository
from app.repositories.gmb_post_google_action_repository import GmbPostGoogleActionRepository
from app.schemas.post import GmbPostResponse
from app.services.gmb_post_publishing_service import GoogleActionReason
from app.services.google_client import (
    GoogleAuthExpiredError,
    GooglePermissionDeniedError,
    GoogleResourceNotFoundError,
)
from sendlo_shared.exceptions import ConflictException, ExternalServiceException, NotFoundException, ValidationException
from sendlo_shared.utils import utcnow
from tests.fake_google_client import FakeGoogleBusinessProfileClient, invalid_request
from tests.test_gmb_post_publishing_service import (
    _APPROVED_BODY,
    _approved_post,
    _enabled_location,
    _make_generation_service,
    _make_publishing_service,
    _publish_failed_post,
    _publish_unknown_post,
    _published_post,
)

pytestmark = pytest.mark.asyncio

_NEW_BODY = "Fresh winter hours: we now open at 8am every weekday."


def _reason(exc_info) -> str:
    return exc_info.value.errors[0]["reason"]


async def _reload(db_session, post, owner_id):
    return await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)


async def _reload_id(db_session, post_id, owner_id):
    return await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post_id, user_id=owner_id)


async def _actions(db_session, post):
    return [(r.action, r.outcome, r.reason) for r in await GmbPostGoogleActionRepository(db_session).list_for_post(post.id)]


async def _update(svc, owner_id, post, **overrides):
    kwargs = dict(title="Winter hours", body=_NEW_BODY, cta_text="Visit us", cta_action_type=None, cta_url=None)
    kwargs.update(overrides)
    return await svc.google_update(user_id=owner_id, post_id=post.id, **kwargs)


async def _published_with_cta(db_session, owner_id):
    client = FakeGoogleBusinessProfileClient()
    location = await _enabled_location(db_session, owner_id, client=client)
    post = await _make_generation_service(db_session).generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )
    svc = _make_publishing_service(db_session, client=client)
    await svc.edit(user_id=owner_id, post_id=post.id, title=None, body=_APPROVED_BODY, cta_text=None,
                   cta_action_type="BOOK", cta_url="https://example.com/book")
    await svc.approve(user_id=owner_id, post_id=post.id)
    return svc, await svc.publish(user_id=owner_id, post_id=post.id), client


# ======================================================================
# google_update
# ======================================================================
async def test_update_patches_the_existing_resource_and_keeps_it_published(db_session):
    owner = uuid.uuid4()
    svc, post, client = await _published_post(db_session, owner)
    resource = post.google_post_resource_id
    expires = post.google_post_content_expires_at
    creates_before = client.create_local_post_calls

    updated = await _update(svc, owner, post, cta_action_type="LEARN_MORE", cta_url="https://example.com/hours")

    assert client.patch_local_post_call_log == [(
        resource,
        {"summary": _NEW_BODY, "callToAction": {"actionType": "LEARN_MORE", "url": "https://example.com/hours"}},
        ["summary", "callToAction"],
    )]
    assert client.create_local_post_calls == creates_before  # never a create
    row = await _reload(db_session, updated, owner)
    assert row.workflow_status == "PUBLISHED"
    assert row.google_post_resource_id == resource  # stable
    assert row.google_post_content_expires_at == expires  # retention never extended
    assert row.approved_body == row.edited_body == _NEW_BODY
    assert row.approved_title == row.edited_title == "Winter hours"
    assert row.approved_cta_text == "Visit us"
    assert (row.approved_cta_action_type, row.approved_cta_url) == ("LEARN_MORE", "https://example.com/hours")
    assert row.google_updated_at is not None and row.google_deleted_at is None
    assert await _actions(db_session, post) == [
        ("GOOGLE_UPDATE", "REQUESTED", None), ("GOOGLE_UPDATE", "SUCCEEDED", None),
    ]
    records = await GmbPostGoogleActionRepository(db_session).list_for_post(post.id)
    assert {r.user_id for r in records} == {owner}
    assert {r.google_post_resource_id for r in records} == {resource}


async def test_update_without_any_cta_masks_only_the_summary(db_session):
    owner = uuid.uuid4()
    svc, post, client = await _published_post(db_session, owner)
    await _update(svc, owner, post)
    (_, fields, mask), = client.patch_local_post_call_log
    assert mask == ["summary"] and fields == {"summary": _NEW_BODY}


async def test_update_removing_a_cta_masks_call_to_action_without_a_value(db_session):
    owner = uuid.uuid4()
    svc, post, client = await _published_with_cta(db_session, owner)
    assert post.approved_cta_action_type == "BOOK"

    await _update(svc, owner, post)

    (_, fields, mask), = client.patch_local_post_call_log
    assert mask == ["summary", "callToAction"] and "callToAction" not in fields
    row = await _reload(db_session, post, owner)
    assert row.approved_cta_action_type is None and row.approved_cta_url is None


async def test_update_retries_once_after_a_rejected_token(db_session):
    owner = uuid.uuid4()
    svc, post, client = await _published_post(db_session, owner)
    client.patch_local_post_queue[post.google_post_resource_id] = [GoogleAuthExpiredError("401")]
    await _update(svc, owner, post)
    assert len(client.patch_local_post_call_log) == 2
    assert (await _reload(db_session, post, owner)).approved_body == _NEW_BODY


async def test_non_owner_update_is_not_found_and_touches_nothing(db_session):
    owner = uuid.uuid4()
    svc, post, client = await _published_post(db_session, owner)
    with pytest.raises(NotFoundException):
        await _update(svc, uuid.uuid4(), post)
    assert client.patch_local_post_call_log == [] and await _actions(db_session, post) == []


@pytest.mark.parametrize("make", ["approved", "failed", "unknown"])
async def test_update_requires_a_published_post(db_session, make):
    owner = uuid.uuid4()
    if make == "approved":
        svc, post, client = await _approved_post(db_session, owner)
    elif make == "failed":
        svc, post, client = await _publish_failed_post(db_session, owner)
    else:
        svc, post, client = await _publish_unknown_post(db_session, owner)
    before = post.workflow_status

    with pytest.raises(ConflictException) as info:
        await _update(svc, owner, post)

    assert _reason(info) == GoogleActionReason.NOT_PUBLISHED
    assert client.patch_local_post_call_log == []
    assert (await _reload(db_session, post, owner)).workflow_status == before  # PUBLISH_UNKNOWN untouched


async def test_update_requires_the_google_resource_id(db_session):
    owner = uuid.uuid4()
    svc, post, client = await _published_post(db_session, owner)
    post.google_post_resource_id = None
    await db_session.commit()
    with pytest.raises(ConflictException) as info:
        await _update(svc, owner, post)
    assert _reason(info) == GoogleActionReason.GOOGLE_LINK_UNAVAILABLE
    assert client.patch_local_post_call_log == []


async def test_an_expired_resource_id_is_not_actionable(db_session):
    owner = uuid.uuid4()
    svc, post, client = await _published_post(db_session, owner)
    assert GmbPostResponse.model_validate(post).can_update_on_google is True
    post.google_post_content_expires_at = utcnow() - timedelta(minutes=1)
    await db_session.commit()
    assert GmbPostResponse.model_validate(post).can_update_on_google is False

    with pytest.raises(ConflictException) as info:
        await _update(svc, owner, post)
    assert _reason(info) == GoogleActionReason.GOOGLE_LINK_UNAVAILABLE
    with pytest.raises(ConflictException):
        await svc.google_unpublish(user_id=owner, post_id=post.id)
    assert client.patch_local_post_call_log == [] and client.delete_local_post_call_log == []


@pytest.mark.parametrize("post_type", [GmbPostType.OFFER, GmbPostType.EVENT])
async def test_update_rejects_offer_and_event_posts(db_session, post_type):
    owner = uuid.uuid4()
    svc, post, client = await _approved_post(db_session, owner, post_type=post_type)
    location_resource = (await _reload(db_session, post, owner)).gmb_location_id
    # such a post can never be published today; force the state to prove the type guard
    post.workflow_status = "PUBLISHED"
    post.google_post_resource_id = f"accounts/x/locations/{location_resource}/localPosts/forced"
    await db_session.commit()

    with pytest.raises(ValidationException) as info:
        await _update(svc, owner, post)
    assert _reason(info) == GoogleActionReason.UNSUPPORTED_POST_TYPE
    assert client.patch_local_post_call_log == []
    assert GmbPostResponse.model_validate(post).can_update_on_google is False


async def test_invalid_content_is_rejected_before_google(db_session):
    owner = uuid.uuid4()
    svc, post, client = await _published_post(db_session, owner)
    with pytest.raises(ValidationException) as info:
        await _update(svc, owner, post, cta_action_type="BOOK", cta_url=None)
    assert _reason(info) == GoogleActionReason.INVALID_CONTENT
    assert client.patch_local_post_call_log == [] and await _actions(db_session, post) == []


async def test_google_rejection_records_failure_and_changes_nothing(db_session):
    owner = uuid.uuid4()
    svc, post, client = await _published_post(db_session, owner)
    resource = post.google_post_resource_id
    client.patch_local_post_queue[resource] = [invalid_request(message="raw-google-detail-xyz")]

    with pytest.raises(ExternalServiceException) as info:
        await _update(svc, owner, post)

    assert _reason(info) == GoogleActionReason.GOOGLE_REJECTED
    row = await _reload(db_session, post, owner)
    assert row.workflow_status == "PUBLISHED" and row.google_post_resource_id == resource
    assert row.approved_body == _APPROVED_BODY and row.google_updated_at is None
    assert await _actions(db_session, post) == [
        ("GOOGLE_UPDATE", "REQUESTED", None), ("GOOGLE_UPDATE", "FAILED", "GOOGLE_REJECTED"),
    ]
    failed = (await GmbPostGoogleActionRepository(db_session).list_for_post(post.id))[-1]
    assert "raw-google-detail-xyz" not in (failed.safe_error or "")


async def test_ambiguous_failure_is_safely_retried_on_the_same_resource(db_session):
    owner = uuid.uuid4()
    svc, post, client = await _published_post(db_session, owner)
    resource = post.google_post_resource_id
    creates = client.create_local_post_calls
    client.patch_local_post_queue[resource] = [ExternalServiceException("timed out")]

    with pytest.raises(ExternalServiceException) as info:
        await _update(svc, owner, post)
    assert _reason(info) == GoogleActionReason.GOOGLE_UNAVAILABLE
    assert (await _reload(db_session, post, owner)).workflow_status == "PUBLISHED"

    await _update(svc, owner, post)  # retry

    assert [c[0] for c in client.patch_local_post_call_log] == [resource, resource]
    assert client.create_local_post_calls == creates
    row = await _reload(db_session, post, owner)
    assert row.google_post_resource_id == resource and row.approved_body == _NEW_BODY


async def test_google_404_on_update_is_a_conflict_and_keeps_the_post(db_session):
    owner = uuid.uuid4()
    svc, post, client = await _published_post(db_session, owner)
    client.patch_local_post_queue[post.google_post_resource_id] = [GoogleResourceNotFoundError("gone")]
    with pytest.raises(ConflictException) as info:
        await _update(svc, owner, post)
    assert _reason(info) == GoogleActionReason.GOOGLE_POST_NOT_FOUND
    row = await _reload(db_session, post, owner)
    assert row.workflow_status == "PUBLISHED" and row.google_post_resource_id is not None
    assert client.create_local_post_calls == 1


async def test_unconfirmed_google_response_is_a_failure(db_session):
    owner = uuid.uuid4()
    svc, post, client = await _published_post(db_session, owner)
    resource = post.google_post_resource_id
    client.patch_local_post_queue[resource] = [{"name": resource, "summary": "something else", "state": "LIVE"}]
    with pytest.raises(ExternalServiceException) as info:
        await _update(svc, owner, post)
    assert _reason(info) == GoogleActionReason.GOOGLE_RESPONSE_MISMATCH
    assert (await _reload(db_session, post, owner)).approved_body == _APPROVED_BODY


async def test_existing_publish_and_edit_semantics_are_unchanged_after_an_update(db_session):
    owner = uuid.uuid4()
    svc, post, client = await _published_post(db_session, owner)
    await _update(svc, owner, post)

    again = await svc.publish(user_id=owner, post_id=post.id)  # idempotent no-op
    assert again.workflow_status == "PUBLISHED" and client.create_local_post_calls == 1

    edited = await svc.edit(user_id=owner, post_id=post.id, title=None, body="A new version", cta_text=None)
    assert edited.workflow_status == "EDITED" and edited.google_post_resource_id is None


# ======================================================================
# google_unpublish
# ======================================================================
async def test_unpublish_deletes_the_exact_resource_and_marks_unpublished(db_session):
    owner = uuid.uuid4()
    svc, post, client = await _published_post(db_session, owner)
    resource = post.google_post_resource_id
    assert GmbPostResponse.model_validate(post).can_unpublish_from_google is True

    row = await svc.google_unpublish(user_id=owner, post_id=post.id)

    assert client.delete_local_post_call_log == [resource]
    assert client.create_local_post_calls == 1  # no replacement
    assert row.workflow_status == "UNPUBLISHED"
    assert row.google_post_resource_id is None and row.google_post_content_expires_at is None
    assert row.google_deleted_at is not None
    dto = GmbPostResponse.model_validate(row)
    assert not dto.can_unpublish_from_google and not dto.can_update_on_google
    assert "google_post_resource_id" not in dto.model_dump()
    assert await _actions(db_session, post) == [
        ("GOOGLE_DELETE", "REQUESTED", None), ("GOOGLE_DELETE", "SUCCEEDED", None),
    ]


async def test_repeated_unpublish_is_idempotent_without_calling_google(db_session):
    owner = uuid.uuid4()
    svc, post, client = await _published_post(db_session, owner)
    await svc.google_unpublish(user_id=owner, post_id=post.id)
    deleted_at = (await _reload(db_session, post, owner)).google_deleted_at

    row = await svc.google_unpublish(user_id=owner, post_id=post.id)

    assert row.workflow_status == "UNPUBLISHED" and row.google_deleted_at == deleted_at
    assert len(client.delete_local_post_call_log) == 1 and client.create_local_post_calls == 1
    assert (await _actions(db_session, post))[-1] == ("GOOGLE_DELETE", "SUCCEEDED", "ALREADY_UNPUBLISHED")


async def test_google_404_on_delete_counts_as_deleted(db_session):
    owner = uuid.uuid4()
    svc, post, client = await _published_post(db_session, owner)
    client.delete_local_post_queue[post.google_post_resource_id] = [GoogleResourceNotFoundError("gone")]

    row = await svc.google_unpublish(user_id=owner, post_id=post.id)

    assert row.workflow_status == "UNPUBLISHED" and row.google_post_resource_id is None
    assert await _actions(db_session, post) == [
        ("GOOGLE_DELETE", "REQUESTED", None), ("GOOGLE_DELETE", "SUCCEEDED", "GOOGLE_ALREADY_DELETED"),
    ]


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (GooglePermissionDeniedError("denied"), GoogleActionReason.GOOGLE_PERMISSION_DENIED),
        (ExternalServiceException("timed out"), GoogleActionReason.GOOGLE_UNAVAILABLE),
    ],
)
async def test_failed_delete_never_marks_unpublished_and_can_be_retried(db_session, error, reason):
    owner = uuid.uuid4()
    svc, post, client = await _published_post(db_session, owner)
    resource = post.google_post_resource_id
    client.delete_local_post_queue[resource] = [error]

    with pytest.raises(ExternalServiceException) as info:
        await svc.google_unpublish(user_id=owner, post_id=post.id)

    assert _reason(info) == reason
    row = await _reload(db_session, post, owner)
    assert row.workflow_status == "PUBLISHED" and row.google_post_resource_id == resource
    assert row.google_deleted_at is None
    assert (await _actions(db_session, post))[-1] == ("GOOGLE_DELETE", "FAILED", reason)

    row = await svc.google_unpublish(user_id=owner, post_id=post.id)  # retry
    assert row.workflow_status == "UNPUBLISHED"
    assert client.delete_local_post_call_log == [resource, resource] and client.create_local_post_calls == 1


async def test_non_owner_unpublish_is_not_found(db_session):
    owner = uuid.uuid4()
    svc, post, client = await _published_post(db_session, owner)
    with pytest.raises(NotFoundException):
        await svc.google_unpublish(user_id=uuid.uuid4(), post_id=post.id)
    assert client.delete_local_post_call_log == [] and await _actions(db_session, post) == []


@pytest.mark.parametrize("make", ["approved", "unknown"])
async def test_unpublish_requires_a_published_post(db_session, make):
    owner = uuid.uuid4()
    maker = _approved_post if make == "approved" else _publish_unknown_post
    svc, post, client = await maker(db_session, owner)
    before = post.workflow_status
    with pytest.raises(ConflictException) as info:
        await svc.google_unpublish(user_id=owner, post_id=post.id)
    assert _reason(info) == GoogleActionReason.NOT_PUBLISHED
    assert client.delete_local_post_call_log == []
    assert (await _reload(db_session, post, owner)).workflow_status == before


async def test_unpublished_post_rejects_approve_publish_and_update_but_can_be_edited(db_session):
    owner = uuid.uuid4()
    svc, post, client = await _published_post(db_session, owner)
    first_resource = post.google_post_resource_id
    await svc.google_unpublish(user_id=owner, post_id=post.id)

    with pytest.raises(ConflictException):
        await svc.approve(user_id=owner, post_id=post.id)
    with pytest.raises(ConflictException):
        await svc.publish(user_id=owner, post_id=post.id)
    with pytest.raises(ConflictException) as info:
        await _update(svc, owner, post)
    assert _reason(info) == GoogleActionReason.NOT_PUBLISHED
    assert client.create_local_post_calls == 1

    await svc.edit(user_id=owner, post_id=post.id, title=None, body="A brand new version", cta_text=None)
    await svc.approve(user_id=owner, post_id=post.id)
    republished = await svc.publish(user_id=owner, post_id=post.id)
    assert republished.workflow_status == "PUBLISHED"
    assert client.create_local_post_calls == 2
    assert republished.google_post_resource_id not in (None, first_resource)


# ======================================================================
# audit retention
# ======================================================================
async def test_audit_resource_ids_expire_with_the_post_retention(db_session):
    owner = uuid.uuid4()
    svc, post, client = await _published_post(db_session, owner)
    await _update(svc, owner, post)
    repo = GmbPostGoogleActionRepository(db_session)

    await repo.clear_expired_content(now=utcnow())
    assert {r.google_post_resource_id for r in await repo.list_for_post(post.id)} == {post.google_post_resource_id}

    cleared = await repo.clear_expired_content(now=post.google_post_content_expires_at + timedelta(seconds=1))

    assert cleared >= 2  # other tests' committed rows may expire too
    records = await repo.list_for_post(post.id)
    assert {r.google_post_resource_id for r in records} == {None}
    assert [(r.action, r.outcome) for r in records] == [("GOOGLE_UPDATE", "REQUESTED"), ("GOOGLE_UPDATE", "SUCCEEDED")]


# ======================================================================
# crash windows: Google succeeded, the final local write did not
# ======================================================================
def _fail_commit_number(monkeypatch, db_session, n: int):
    """Make the n-th `commit()` from now raise (as a lost DB connection would);
    every other commit runs normally."""
    real = db_session.commit
    calls = {"n": 0}

    async def flaky():
        calls["n"] += 1
        if calls["n"] == n:
            raise ConnectionError("database unavailable")
        return await real()

    monkeypatch.setattr(db_session, "commit", flaky)
    return lambda: monkeypatch.setattr(db_session, "commit", real)


async def test_patch_succeeds_but_local_write_fails_then_retry_is_safe(db_session, monkeypatch):
    owner = uuid.uuid4()
    svc, post, client = await _published_post(db_session, owner)
    resource, post_id = post.google_post_resource_id, post.id
    restore = _fail_commit_number(monkeypatch, db_session, 2)  # 1 = REQUESTED audit, 2 = outcome

    with pytest.raises(ConnectionError):
        await _update(svc, owner, post)
    await db_session.rollback()  # what the request's session teardown does
    restore()

    post = row = await _reload_id(db_session, post_id, owner)
    assert len(client.patch_local_post_call_log) == 1  # Google WAS changed
    # ...but nothing local claims it: no success, no new content, same link
    assert row.workflow_status == "PUBLISHED" and row.google_post_resource_id == resource
    assert row.approved_body == _APPROVED_BODY and row.google_updated_at is None
    assert await _actions(db_session, post) == [("GOOGLE_UPDATE", "REQUESTED", None)]

    await _update(svc, owner, post)  # the owner retries

    assert [c[0] for c in client.patch_local_post_call_log] == [resource, resource]
    assert client.create_local_post_calls == 1  # never a duplicate
    row = await _reload(db_session, post, owner)
    assert row.approved_body == _NEW_BODY and row.google_post_resource_id == resource
    assert row.google_updated_at is not None
    assert [a[1] for a in await _actions(db_session, post)] == ["REQUESTED", "REQUESTED", "SUCCEEDED"]


async def test_delete_succeeds_but_local_write_fails_then_retry_reaches_unpublished(db_session, monkeypatch):
    owner = uuid.uuid4()
    svc, post, client = await _published_post(db_session, owner)
    resource, post_id = post.google_post_resource_id, post.id
    restore = _fail_commit_number(monkeypatch, db_session, 2)

    with pytest.raises(ConnectionError):
        await svc.google_unpublish(user_id=owner, post_id=post_id)
    await db_session.rollback()
    restore()

    post = row = await _reload_id(db_session, post_id, owner)
    assert client.delete_local_post_call_log == [resource]  # gone on Google
    assert row.workflow_status == "PUBLISHED" and row.google_post_resource_id == resource
    assert row.google_deleted_at is None
    assert await _actions(db_session, post) == [("GOOGLE_DELETE", "REQUESTED", None)]  # no false success

    # Google now answers 404 for the already-deleted post
    client.delete_local_post_queue[resource] = [GoogleResourceNotFoundError("gone")]
    row = await svc.google_unpublish(user_id=owner, post_id=post.id)

    assert row.workflow_status == "UNPUBLISHED" and row.google_post_resource_id is None
    assert row.google_deleted_at is not None
    assert client.delete_local_post_call_log == [resource, resource] and client.create_local_post_calls == 1
    assert (await _actions(db_session, post))[-1] == ("GOOGLE_DELETE", "SUCCEEDED", "GOOGLE_ALREADY_DELETED")


async def test_failed_requested_audit_commit_never_calls_google(db_session, monkeypatch):
    owner = uuid.uuid4()
    svc, post, client = await _published_post(db_session, owner)
    post_id = post.id
    for attempt in (
        lambda: svc.google_update(user_id=owner, post_id=post_id, title=None, body=_NEW_BODY, cta_text=None),
        lambda: svc.google_unpublish(user_id=owner, post_id=post_id),
    ):
        restore = _fail_commit_number(monkeypatch, db_session, 1)  # the REQUESTED audit commit
        with pytest.raises(ConnectionError):
            await attempt()
        await db_session.rollback()
        restore()
    row = await _reload_id(db_session, post_id, owner)
    assert row.workflow_status == "PUBLISHED"
    assert client.patch_local_post_call_log == [] and client.delete_local_post_call_log == []
    assert await _actions(db_session, row) == []


# ======================================================================
# UNPUBLISHED -> edit -> approve -> ordinary publish
# ======================================================================
async def test_unpublished_post_republishes_as_a_new_resource_with_fresh_lifecycle(db_session):
    owner = uuid.uuid4()
    svc, post, client = await _published_post(db_session, owner)
    first = post.google_post_resource_id
    await _update(svc, owner, post)
    await svc.google_unpublish(user_id=owner, post_id=post.id)

    await svc.edit(user_id=owner, post_id=post.id, title="Back again", body="A brand new version of this post.",
                   cta_text=None, cta_action_type="BOOK", cta_url="https://example.com/book")
    approved = await svc.approve(user_id=owner, post_id=post.id)
    assert approved.workflow_status == "APPROVED"
    republished = await svc.publish(user_id=owner, post_id=post.id)

    assert client.create_local_post_calls == 2
    (_, payload) = client.create_local_post_call_log[-1]
    assert payload["summary"] == "A brand new version of this post."
    assert payload["callToAction"] == {"actionType": "BOOK", "url": "https://example.com/book"}
    row = await _reload(db_session, republished, owner)
    assert row.workflow_status == "PUBLISHED"
    assert row.google_post_resource_id not in (None, first)
    assert row.google_post_content_expires_at is not None
    # the previous Google post's lifecycle does not carry over to the new one
    assert row.google_deleted_at is None and row.google_updated_at is None
    dto = GmbPostResponse.model_validate(row)
    assert dto.can_update_on_google and dto.can_unpublish_from_google

    # and the new resource is the one the live actions now address
    second = row.google_post_resource_id
    await _update(svc, owner, row, body="Tweaked text for the new version.")
    assert client.patch_local_post_call_log[-1][0] == second
    await svc.google_unpublish(user_id=owner, post_id=post.id)
    assert client.delete_local_post_call_log == [first, second]
