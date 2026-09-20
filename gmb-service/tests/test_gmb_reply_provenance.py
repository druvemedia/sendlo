"""GMB-9C: reply provenance (`origin`/`approved_by`) and owner-replace
publishing (`published_text`).

Run against the real (migrated) `gmb` schema via the rollback `db_session`
fixture, with `FakeGoogleBusinessProfileClient` standing in for Google.
Reuses `test_gmb_reply_publishing_service.py`'s seeding/service helpers —
same fixed approved text (`"Thank you so much for your kind review!"`), same
`FakeGoogleBusinessProfileClient` conventions — rather than duplicating them.

No new lock, no new workflow state, no automation: every test here still
drives the plain manual GENERATED -> EDITED -> APPROVED -> PUBLISHED /
PUBLISH_FAILED / CONFLICT machinery exactly as GMB-4/GMB-5 defined it.
"""

from __future__ import annotations

import uuid

import pytest

from app.repositories.gmb_reply_generation_attempt_repository import (
    GmbReplyGenerationAttemptRepository,
)
from app.repositories.gmb_review_repository import GmbReviewRepository
from sendlo_shared.exceptions import ConflictException, ExternalServiceException
from tests.fake_google_client import FakeGoogleBusinessProfileClient
from tests.test_gmb_reply_publishing_service import (
    _approved_review,
    _enabled_location_with_review,
    _make_service,
)

pytestmark = pytest.mark.asyncio

_APPROVED_TEXT = "Thank you so much for your kind review!"
_TEXT_B = "Thank you again for visiting our salon!"
_TEXT_C = "We loved having you — thank you once more!"


async def _current(db_session, review_id):
    return await GmbReplyGenerationAttemptRepository(db_session).get_current(review_id)


def _google_shows(client: FakeGoogleBusinessProfileClient, resource: str, comment: str | None) -> None:
    """Queues exactly ONE `get_review` response for `resource` carrying
    `comment` as Google's current reply — consumed by the very next
    `get_review` call (the pre-publish read, unless a prior call has
    already drained an earlier queued item). `FakeGoogleBusinessProfileClient`
    does NOT remember what `update_review_reply` was actually called
    with, so every test that needs `publish()`'s PRE-PUBLISH read to see
    a specific "Google already has this" state must queue it explicitly
    — omitting this is what made an earlier version of these tests
    silently exercise CASE B (empty reply) instead of the intended CASE C
    (owner-replace) on every call after the first."""
    client.get_review_queue.setdefault(resource, []).append(
        {"name": resource, "reviewReply": ({"comment": comment} if comment else {})}
    )


async def _publish_text(service, client, review, owner_id, *, google_currently_shows: str, text: str) -> None:
    """Owner edits the CURRENT attempt to `text`, re-approves it, and
    publishes — the exact re-approval + re-publish sequence the bug
    report describes. `google_currently_shows` is queued as the
    pre-publish read's result, i.e. Sendlo's own last confirmed
    `published_text` — reused for the multi-hop A -> B -> C tests."""
    await service.edit(user_id=owner_id, review_id=review.id, reply_text=text)
    await service.approve(user_id=owner_id, review_id=review.id)
    _google_shows(client, review.google_review_resource, google_currently_shows)
    await service.publish(user_id=owner_id, review_id=review.id)


# ----------------------------------------------------------------------
# 1-2: origin / approved_by wiring through the plain manual flow
# ----------------------------------------------------------------------
async def test_manual_generation_sets_origin_owner(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    _location, review = await _enabled_location_with_review(db_session, owner_id, client=client)
    service = _make_service(db_session, client=client)

    await service.generate(user_id=owner_id, review_id=review.id, regenerate=False)

    attempt = await _current(db_session, review.id)
    assert attempt.origin == "OWNER"
    assert attempt.approved_by is None  # not yet approved


async def test_approval_sets_approved_by_owner_and_preserves_origin(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    _location, review = await _enabled_location_with_review(db_session, owner_id, client=client)
    service = _make_service(db_session, client=client)
    await service.generate(user_id=owner_id, review_id=review.id, regenerate=False)

    await service.approve(user_id=owner_id, review_id=review.id)

    attempt = await _current(db_session, review.id)
    assert attempt.approved_by == "OWNER"
    assert attempt.origin == "OWNER"
    assert attempt.published_text is None  # approve() never touches it


async def test_edit_does_not_alter_origin_or_approved_by(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    _location, review = await _enabled_location_with_review(db_session, owner_id, client=client)
    service = _make_service(db_session, client=client)
    await service.generate(user_id=owner_id, review_id=review.id, regenerate=False)
    await service.approve(user_id=owner_id, review_id=review.id)

    await service.edit(user_id=owner_id, review_id=review.id, reply_text="Changed my mind on the wording.")

    attempt = await _current(db_session, review.id)
    assert attempt.origin == "OWNER"
    assert attempt.approved_by == "OWNER"  # frozen at the earlier approval, exactly like approved_text/approved_at


# ----------------------------------------------------------------------
# 3-4: published_text on first publish / idempotent publish
# ----------------------------------------------------------------------
async def test_first_publish_stores_published_text(db_session):
    owner_id = uuid.uuid4()
    service, review, client = await _approved_review(db_session, owner_id)

    outcome = await service.publish(user_id=owner_id, review_id=review.id)

    assert outcome["reply"]["published_text"] == _APPROVED_TEXT
    attempt = await _current(db_session, review.id)
    assert attempt.published_text == _APPROVED_TEXT
    assert client.update_review_reply_calls == 1


async def test_idempotent_publish_google_already_has_text_populates_published_text_without_a_put(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    client.get_review_queue[review.google_review_resource] = [
        {"name": review.google_review_resource, "reviewReply": {"comment": _APPROVED_TEXT}}
    ]

    outcome = await service.publish(user_id=owner_id, review_id=review.id)

    assert outcome["reply"]["workflow_status"] == "PUBLISHED"
    assert outcome["reply"]["published_text"] == _APPROVED_TEXT
    assert client.update_review_reply_calls == 0  # CASE A: no unnecessary write


# ----------------------------------------------------------------------
# 5-6-7: owner-replace (CASE C) vs. foreign reply (CASE D)
# ----------------------------------------------------------------------
async def test_owner_can_replace_their_own_previously_published_reply(db_session):
    """The exact bug report: publish A, edit+approve to B, publish again —
    must succeed and overwrite, never CONFLICT. The pre-publish read is
    explicitly made to show A (Sendlo's own prior publication), since the
    fake client does not remember `update_review_reply` calls itself —
    see `_google_shows`."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)  # approved_text = A
    await service.publish(user_id=owner_id, review_id=review.id)  # publishes A, published_text = A
    assert client.update_review_reply_calls == 1

    await service.edit(user_id=owner_id, review_id=review.id, reply_text=_TEXT_B)
    await service.approve(user_id=owner_id, review_id=review.id)
    _google_shows(client, review.google_review_resource, _APPROVED_TEXT)  # Google still shows Sendlo's own A

    outcome = await service.publish(user_id=owner_id, review_id=review.id)

    assert outcome["reply"]["workflow_status"] == "PUBLISHED"  # never CONFLICT
    assert outcome["reply"]["published_text"] == _TEXT_B
    assert client.update_review_reply_calls == 2  # the PUT did happen
    assert client.update_review_reply_call_log[-1] == (review.google_review_resource, _TEXT_B)


async def test_foreign_reply_still_produces_conflict_and_is_never_overwritten(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    await service.publish(user_id=owner_id, review_id=review.id)  # published_text = _APPROVED_TEXT

    await service.edit(user_id=owner_id, review_id=review.id, reply_text=_TEXT_B)
    await service.approve(user_id=owner_id, review_id=review.id)
    # Someone (or something) else replaced Google's reply with neither our
    # old publication nor the new approved text.
    client.get_review_queue[review.google_review_resource] = [
        {"name": review.google_review_resource, "reviewReply": {"comment": "A totally different, pre-existing reply"}}
    ]

    with pytest.raises(ConflictException):
        await service.publish(user_id=owner_id, review_id=review.id)

    assert client.update_review_reply_calls == 1  # no second PUT
    attempt = await _current(db_session, review.id)
    assert attempt.workflow_status == "CONFLICT"
    assert attempt.published_text == _APPROVED_TEXT  # unchanged — still the last CONFIRMED publish


async def test_published_text_null_means_owner_replace_branch_is_unavailable(db_session):
    """No prior successful publish on this attempt at all (published_text
    is NULL) — a differing Google reply is a plain CONFLICT, exactly the
    pre-GMB-9C behavior."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    attempt = await _current(db_session, review.id)
    assert attempt.published_text is None
    client.get_review_queue[review.google_review_resource] = [
        {"name": review.google_review_resource, "reviewReply": {"comment": "A totally different, pre-existing reply"}}
    ]

    with pytest.raises(ConflictException):
        await service.publish(user_id=owner_id, review_id=review.id)

    assert client.update_review_reply_calls == 0
    attempt = await _current(db_session, review.id)
    assert attempt.workflow_status == "CONFLICT"
    assert attempt.published_text is None


# ----------------------------------------------------------------------
# Exact-text safety property: no fuzzy match of any kind
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    "google_comment",
    [
        "thank you so much for your kind review!",  # case-different
        " Thank you so much for your kind review! ",  # whitespace-padded
        "Thank you so much for your kind review",  # missing trailing punctuation
        "Thank you so much for your kind review!!",  # extra punctuation
        "Thank",  # substring
        "Thank you so much for your kind review! Extra.",  # superstring
    ],
)
async def test_near_matches_of_published_text_are_not_treated_as_the_same_text(db_session, google_comment):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    await service.publish(user_id=owner_id, review_id=review.id)  # published_text = _APPROVED_TEXT exactly
    await service.edit(user_id=owner_id, review_id=review.id, reply_text=_TEXT_B)
    await service.approve(user_id=owner_id, review_id=review.id)
    client.get_review_queue[review.google_review_resource] = [
        {"name": review.google_review_resource, "reviewReply": {"comment": google_comment}}
    ]

    with pytest.raises(ConflictException):
        await service.publish(user_id=owner_id, review_id=review.id)

    assert client.update_review_reply_calls == 1  # still just the original publish; no owner-replace PUT


# ----------------------------------------------------------------------
# 8-9: edit / re-approve preserve published_text until a real publish
# ----------------------------------------------------------------------
async def test_edit_after_publish_preserves_published_text(db_session):
    owner_id = uuid.uuid4()
    service, review, _client = await _approved_review(db_session, owner_id)
    await service.publish(user_id=owner_id, review_id=review.id)

    await service.edit(user_id=owner_id, review_id=review.id, reply_text=_TEXT_B)

    attempt = await _current(db_session, review.id)
    assert attempt.published_text == _APPROVED_TEXT  # untouched
    assert attempt.workflow_status == "EDITED"


async def test_reapprove_after_publish_preserves_published_text_until_the_next_publish(db_session):
    owner_id = uuid.uuid4()
    service, review, _client = await _approved_review(db_session, owner_id)
    await service.publish(user_id=owner_id, review_id=review.id)
    await service.edit(user_id=owner_id, review_id=review.id, reply_text=_TEXT_B)

    await service.approve(user_id=owner_id, review_id=review.id)

    attempt = await _current(db_session, review.id)
    assert attempt.approved_text == _TEXT_B
    assert attempt.published_text == _APPROVED_TEXT  # still the OLD confirmed text — not yet re-published


# ----------------------------------------------------------------------
# 10: multiple sequential owner replacements, A -> B -> C
# ----------------------------------------------------------------------
async def test_multiple_sequential_owner_replacements_all_succeed(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    await service.publish(user_id=owner_id, review_id=review.id)  # A
    assert (await _current(db_session, review.id)).published_text == _APPROVED_TEXT

    await _publish_text(service, client, review, owner_id, google_currently_shows=_APPROVED_TEXT, text=_TEXT_B)  # A -> B
    attempt = await _current(db_session, review.id)
    assert attempt.workflow_status == "PUBLISHED"  # never CONFLICT
    assert attempt.published_text == _TEXT_B
    assert client.update_review_reply_call_log[-1] == (review.google_review_resource, _TEXT_B)

    await _publish_text(service, client, review, owner_id, google_currently_shows=_TEXT_B, text=_TEXT_C)  # B -> C
    attempt = await _current(db_session, review.id)
    assert attempt.workflow_status == "PUBLISHED"  # never CONFLICT
    assert attempt.published_text == _TEXT_C
    assert client.update_review_reply_call_log[-1] == (review.google_review_resource, _TEXT_C)

    assert client.update_review_reply_calls == 3  # A, B, C — one PUT per hop, never a CONFLICT
    assert client.get_review_calls == 3  # one pre-publish read per publish() call


# ----------------------------------------------------------------------
# 11: publish failure does not falsely advance published_text
# ----------------------------------------------------------------------
async def test_definitive_write_failure_does_not_advance_published_text(db_session):
    """Enters CASE C (the pre-publish read shows Sendlo's own prior
    publication A), the write itself then fails definitively — published_text
    must remain A, not B, and the CASE C write attempt must actually have
    been made (proving this isn't just CASE D short-circuiting)."""
    from app.services.google_client import GooglePermissionDeniedError

    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    await service.publish(user_id=owner_id, review_id=review.id)  # published_text = _APPROVED_TEXT
    await service.edit(user_id=owner_id, review_id=review.id, reply_text=_TEXT_B)
    await service.approve(user_id=owner_id, review_id=review.id)
    _google_shows(client, review.google_review_resource, _APPROVED_TEXT)  # CASE C: Google still shows A
    client.update_review_reply_queue[review.google_review_resource] = [GooglePermissionDeniedError("denied")]

    with pytest.raises(ExternalServiceException):
        await service.publish(user_id=owner_id, review_id=review.id)

    assert client.update_review_reply_calls == 2  # the CASE C write WAS attempted (1 from the first publish)
    attempt = await _current(db_session, review.id)
    assert attempt.workflow_status == "PUBLISH_FAILED"
    assert attempt.published_text == _APPROVED_TEXT  # still the last CONFIRMED publish, not B


async def test_ambiguous_write_that_never_applied_leaves_published_text_untouched(db_session):
    """CASE C is entered (pre-publish read shows A), the write raises an
    ambiguous error, and the FOLLOW-UP reconciliation read finds no reply
    at all (the write never applied) — `_reconcile_unknown_outcome`'s own
    "no comment -> PUBLISH_FAILED, safe to retry" rule (unchanged by
    GMB-9C) applies, and `published_text` must not advance to the
    unconfirmed B."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    await service.publish(user_id=owner_id, review_id=review.id)  # published_text = _APPROVED_TEXT
    await service.edit(user_id=owner_id, review_id=review.id, reply_text=_TEXT_B)
    await service.approve(user_id=owner_id, review_id=review.id)
    _google_shows(client, review.google_review_resource, _APPROVED_TEXT)  # pre-publish read: CASE C
    client.get_review_queue[review.google_review_resource].append(
        {"name": review.google_review_resource}  # reconciliation read: no reply at all
    )
    client.update_review_reply_queue[review.google_review_resource] = [ExternalServiceException("timed out")]

    with pytest.raises(ExternalServiceException):
        await service.publish(user_id=owner_id, review_id=review.id)

    assert client.get_review_calls == 3  # first publish + this publish's pre-check + its reconciliation
    attempt = await _current(db_session, review.id)
    assert attempt.workflow_status == "PUBLISH_FAILED"
    assert attempt.published_text == _APPROVED_TEXT


async def test_ambiguous_write_reconciled_to_unchanged_google_state_is_still_conflict(db_session):
    """CASE C is entered, the write raises an ambiguous error, and the
    reconciliation read finds Google UNCHANGED — still showing Sendlo's
    own A, not the new B. `_reconcile_unknown_outcome`'s own comparison
    (unchanged by GMB-9C — see its own docstring and this class's
    "ambiguous outcome" note) only recognizes a match against the NEW
    `approved_text`, so this reconciles as CONFLICT, exactly as it did
    before GMB-9C — `published_text` must not advance to the unconfirmed
    B either way."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    await service.publish(user_id=owner_id, review_id=review.id)  # published_text = _APPROVED_TEXT
    await service.edit(user_id=owner_id, review_id=review.id, reply_text=_TEXT_B)
    await service.approve(user_id=owner_id, review_id=review.id)
    _google_shows(client, review.google_review_resource, _APPROVED_TEXT)  # pre-publish read: CASE C
    client.get_review_queue[review.google_review_resource].append(
        {"name": review.google_review_resource, "reviewReply": {"comment": _APPROVED_TEXT}}  # reconciliation: still A
    )
    client.update_review_reply_queue[review.google_review_resource] = [ExternalServiceException("timed out")]

    with pytest.raises(ConflictException):
        await service.publish(user_id=owner_id, review_id=review.id)

    attempt = await _current(db_session, review.id)
    assert attempt.workflow_status == "CONFLICT"
    assert attempt.published_text == _APPROVED_TEXT  # never advanced to the unconfirmed B


async def test_ambiguous_write_that_did_apply_advances_published_text_to_the_new_text(db_session):
    """The mirror case: CASE C is entered, the write actually landed
    before the timeout — reconciliation must recognize B as published
    and advance published_text to B, same as any other confirmed
    publish."""
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    await service.publish(user_id=owner_id, review_id=review.id)  # published_text = _APPROVED_TEXT
    await service.edit(user_id=owner_id, review_id=review.id, reply_text=_TEXT_B)
    await service.approve(user_id=owner_id, review_id=review.id)
    _google_shows(client, review.google_review_resource, _APPROVED_TEXT)  # pre-publish read: CASE C
    client.get_review_queue[review.google_review_resource].append(
        {"name": review.google_review_resource, "reviewReply": {"comment": _TEXT_B}}  # reconciliation: B landed
    )
    client.update_review_reply_queue[review.google_review_resource] = [ExternalServiceException("timed out")]

    outcome = await service.publish(user_id=owner_id, review_id=review.id)

    assert outcome["reply"]["workflow_status"] == "PUBLISHED"
    assert outcome["reply"]["published_text"] == _TEXT_B


# ----------------------------------------------------------------------
# 12: ambiguous reconcile still preserves CONFLICT semantics unchanged
# ----------------------------------------------------------------------
async def test_ambiguous_write_reconciled_to_a_foreign_reply_is_still_conflict(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    client.update_review_reply_queue[review.google_review_resource] = [
        ExternalServiceException("timed out")
    ]
    client.get_review_queue[review.google_review_resource] = [
        {"name": review.google_review_resource},  # pre-publish: no reply yet
        {"name": review.google_review_resource, "reviewReply": {"comment": "Someone else's reply"}},
    ]

    with pytest.raises(ConflictException):
        await service.publish(user_id=owner_id, review_id=review.id)

    attempt = await _current(db_session, review.id)
    assert attempt.workflow_status == "CONFLICT"
    assert attempt.published_text is None  # never confirmed published


# ----------------------------------------------------------------------
# 14: locking is preserved — the owner-replace decision still happens
# inside the SAME per-review lock as everything else
# ----------------------------------------------------------------------
async def test_owner_replace_publish_still_uses_the_existing_per_review_lock(db_session):
    from app.core.config import get_settings
    from sendlo_shared.redis import RedisClient

    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    service, review, _client = await _approved_review(db_session, owner_id, client=client)
    await service.publish(user_id=owner_id, review_id=review.id)
    await service.edit(user_id=owner_id, review_id=review.id, reply_text=_TEXT_B)
    await service.approve(user_id=owner_id, review_id=review.id)

    redis = RedisClient(get_settings().redis_url)
    lock_key = f"gmb-reply-gen:{review.id}"
    held = await redis.acquire_idempotency_lock(lock_key, ttl_seconds=30)
    assert held is True
    try:
        racing_service = _make_service(db_session, client=client, redis=redis)
        with pytest.raises(ConflictException):
            await racing_service.publish(user_id=owner_id, review_id=review.id)
    finally:
        await redis.release_idempotency_lock(lock_key)
    assert client.update_review_reply_calls == 1  # the owner-replace write never raced ahead of the lock
