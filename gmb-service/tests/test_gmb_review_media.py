"""GMB-9A: review media (Google v4 `reviewMediaItems[]`) and reviewer photo.

Three layers, all against fixtures shaped like Google's documented v4 Review
resource — no real Google call is ever made:
  - `parse_review_media_items` / `sanitize_google_url`: pure normalization,
    including the defensive bounds.
  - `ReviewSyncService`: media and profile photo reach `gmb_reviews` and are
    overwritten on every sync (real, migrated `gmb` schema).
  - Retention: media lives on the review row, so it is deleted with it, and
    an expired-but-unswept review is not served (`ReviewQueryService`).
The HTTP-level response shape is covered in `test_reviews_api.py`.
"""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app.services.google_client import (
    MAX_REVIEW_MEDIA_ITEMS,
    MAX_REVIEW_MEDIA_LABEL_LENGTH,
    MAX_REVIEW_MEDIA_URL_LENGTH,
    parse_review_media_items,
    sanitize_google_url,
)
from app.services.review_query_service import ReviewQueryService
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_reply_generation_attempt_repository import (
    GmbReplyGenerationAttemptRepository,
)
from sendlo_shared.exceptions import NotFoundException
from tests.fake_google_client import FakeGoogleBusinessProfileClient
from tests.test_review_sync_service import _LOCATION_RESOURCE, _review, _setup

_IMG_1 = "https://lh3.googleusercontent.com/p/AF1QipImage1"
_IMG_2 = "https://lh3.googleusercontent.com/p/AF1QipImage2"
_IMG_3 = "https://lh3.googleusercontent.com/p/AF1QipImage3"
_VIDEO_THUMB = "https://lh3.googleusercontent.com/p/AF1QipVideoThumb"
_VIDEO_URL = "https://video.googleusercontent.com/v/AF1QipVideo"
_PHOTO = "https://lh3.googleusercontent.com/a/reviewer-photo"


def _review_with(*, media=None, reviewer=None, update_time="2026-08-01T00:00:00Z", review_id="rev-1") -> dict:
    raw = _review(review_id=review_id, update_time=update_time)
    if media is not None:
        raw["reviewMediaItems"] = media
    if reviewer is not None:
        raw["reviewer"] = reviewer
    return raw


async def _sync(db_session, raw_reviews_by_pass: list[list[dict]]):
    """Run one `sync_location` per entry of `raw_reviews_by_pass`, returning
    the stored review of the FIRST review in the LAST pass."""
    client = FakeGoogleBusinessProfileClient()
    sync_service, location, account, review_repo, events, client = await _setup(db_session, google_client=client)
    stored = None
    for raw_reviews in raw_reviews_by_pass:
        client.review_pages[_LOCATION_RESOURCE] = [{"reviews": raw_reviews}]
        await sync_service.sync_location(location=location, account=account)
        stored = await review_repo.get_by_location_and_google_id(location.id, raw_reviews[0]["reviewId"])
    return stored, location, review_repo


# ----------------------------------------------------------------------
# Pure normalization (Google mapping + defensive bounds)
# ----------------------------------------------------------------------
def test_parse_single_image():
    items = parse_review_media_items([{"thumbnailUrl": _IMG_1}])
    assert items == [{"type": "IMAGE", "thumbnail_url": _IMG_1, "video_url": None, "label": None}]


def test_parse_video_is_video_iff_video_url_present():
    items = parse_review_media_items([{"thumbnailUrl": _VIDEO_THUMB, "videoUrl": _VIDEO_URL}])
    assert items == [{"type": "VIDEO", "thumbnail_url": _VIDEO_THUMB, "video_url": _VIDEO_URL, "label": None}]


def test_parse_mixed_preserves_google_order_and_labels():
    items = parse_review_media_items(
        [
            {"thumbnailUrl": _IMG_1, "thumbnailLabel": "The dessert"},
            {"thumbnailUrl": _VIDEO_THUMB, "videoUrl": _VIDEO_URL, "thumbnailLabel": "Kitchen tour"},
            {"thumbnailUrl": _IMG_2},
        ]
    )
    assert [i["type"] for i in items] == ["IMAGE", "VIDEO", "IMAGE"]
    assert [i["thumbnail_url"] for i in items] == [_IMG_1, _VIDEO_THUMB, _IMG_2]
    assert [i["label"] for i in items] == ["The dessert", "Kitchen tour", None]


@pytest.mark.parametrize("raw", [None, [], {}, "x", 5, [None], ["x"], [{}], [{"thumbnailLabel": "no url"}]])
def test_parse_absent_or_unusable_input_is_empty_list(raw):
    assert parse_review_media_items(raw) == []


def test_parse_never_truncates_urls_and_drops_bad_items():
    too_long = "https://lh3.googleusercontent.com/" + "a" * MAX_REVIEW_MEDIA_URL_LENGTH
    assert len(too_long) > MAX_REVIEW_MEDIA_URL_LENGTH
    items = parse_review_media_items(
        [
            {"thumbnailUrl": too_long},  # over-long thumbnail -> dropped
            {"thumbnailUrl": _VIDEO_THUMB, "videoUrl": too_long},  # over-long video -> dropped, NOT an IMAGE
            {"thumbnailUrl": "javascript:alert(1)"},  # non-http(s) -> dropped
            {"thumbnailUrl": "//no-scheme.example/x.jpg"},  # no scheme -> dropped
            {"thumbnailUrl": _IMG_1},  # the only usable one
        ]
    )
    assert [i["thumbnail_url"] for i in items] == [_IMG_1]
    assert items[0]["type"] == "IMAGE"


def test_parse_url_at_exact_limit_is_kept():
    url = "https://x.example/" + "a" * (MAX_REVIEW_MEDIA_URL_LENGTH - len("https://x.example/"))
    assert len(url) == MAX_REVIEW_MEDIA_URL_LENGTH
    assert sanitize_google_url(url) == url
    assert sanitize_google_url(url + "a") is None


def test_parse_overlong_label_is_truncated_not_dropped():
    items = parse_review_media_items([{"thumbnailUrl": _IMG_1, "thumbnailLabel": "L" * 1000}])
    assert len(items) == 1
    assert items[0]["label"] == "L" * MAX_REVIEW_MEDIA_LABEL_LENGTH


def test_parse_label_control_characters_stripped_and_blank_label_is_none():
    items = parse_review_media_items(
        [
            {"thumbnailUrl": _IMG_1, "thumbnailLabel": "Nice\x00 view\n"},
            {"thumbnailUrl": _IMG_2, "thumbnailLabel": "   "},
            {"thumbnailUrl": _IMG_3, "thumbnailLabel": 42},
        ]
    )
    assert [i["label"] for i in items] == ["Nice view", None, None]


def test_parse_excessive_media_count_is_capped_keeping_first_items():
    raw = [{"thumbnailUrl": f"https://lh3.googleusercontent.com/p/img{n}"} for n in range(MAX_REVIEW_MEDIA_ITEMS + 15)]
    items = parse_review_media_items(raw)
    assert len(items) == MAX_REVIEW_MEDIA_ITEMS
    assert items[0]["thumbnail_url"].endswith("img0")
    assert items[-1]["thumbnail_url"].endswith(f"img{MAX_REVIEW_MEDIA_ITEMS - 1}")


def test_parse_output_never_contains_raw_google_keys():
    items = parse_review_media_items([{"thumbnailUrl": _IMG_1, "thumbnailLabel": "x", "videoUrl": None, "name": "n"}])
    assert set(items[0]) == {"type", "thumbnail_url", "video_url", "label"}


# ----------------------------------------------------------------------
# Sync persistence
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_sync_persists_one_image(db_session):
    stored, _, _ = await _sync(db_session, [[_review_with(media=[{"thumbnailUrl": _IMG_1}])]])
    assert stored.review_media_items == [
        {"type": "IMAGE", "thumbnail_url": _IMG_1, "video_url": None, "label": None}
    ]


@pytest.mark.asyncio
async def test_sync_persists_multiple_images(db_session):
    media = [{"thumbnailUrl": _IMG_1}, {"thumbnailUrl": _IMG_2}, {"thumbnailUrl": _IMG_3}]
    stored, _, _ = await _sync(db_session, [[_review_with(media=media)]])
    assert [i["thumbnail_url"] for i in stored.review_media_items] == [_IMG_1, _IMG_2, _IMG_3]
    assert {i["type"] for i in stored.review_media_items} == {"IMAGE"}


@pytest.mark.asyncio
async def test_sync_persists_video(db_session):
    media = [{"thumbnailUrl": _VIDEO_THUMB, "videoUrl": _VIDEO_URL}]
    stored, _, _ = await _sync(db_session, [[_review_with(media=media)]])
    assert stored.review_media_items == [
        {"type": "VIDEO", "thumbnail_url": _VIDEO_THUMB, "video_url": _VIDEO_URL, "label": None}
    ]


@pytest.mark.asyncio
async def test_sync_persists_mixed_media_and_preserves_labels(db_session):
    media = [
        {"thumbnailUrl": _IMG_1, "thumbnailLabel": "The dessert"},
        {"thumbnailUrl": _VIDEO_THUMB, "videoUrl": _VIDEO_URL, "thumbnailLabel": "Kitchen tour"},
    ]
    stored, _, _ = await _sync(db_session, [[_review_with(media=media)]])
    assert [(i["type"], i["label"]) for i in stored.review_media_items] == [
        ("IMAGE", "The dessert"),
        ("VIDEO", "Kitchen tour"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("media", [[], None, "absent"])
async def test_sync_review_without_media_stores_empty_list(db_session, media):
    raw = _review_with() if media == "absent" else _review_with(media=media)
    if media is None:
        raw["reviewMediaItems"] = None
    stored, _, _ = await _sync(db_session, [[raw]])
    assert stored.review_media_items == []


@pytest.mark.asyncio
async def test_sync_overwrites_old_media_with_new_list(db_session):
    first = _review_with(media=[{"thumbnailUrl": _IMG_1, "thumbnailLabel": "old"}])
    second = _review_with(
        media=[{"thumbnailUrl": _IMG_2}, {"thumbnailUrl": _VIDEO_THUMB, "videoUrl": _VIDEO_URL}],
        update_time="2026-08-02T00:00:00Z",
    )
    stored, _, _ = await _sync(db_session, [[first], [second]])
    assert [i["thumbnail_url"] for i in stored.review_media_items] == [_IMG_2, _VIDEO_THUMB]
    assert _IMG_1 not in str(stored.review_media_items)


@pytest.mark.asyncio
async def test_sync_overwrites_media_even_when_review_update_time_is_unchanged(db_session):
    """Media is overwritten on EVERY sync — it must not depend on Google
    bumping the review's own `updateTime`."""
    first = _review_with(media=[{"thumbnailUrl": _IMG_1}])
    second = _review_with(media=[{"thumbnailUrl": _IMG_2}])  # identical updateTime
    stored, _, _ = await _sync(db_session, [[first], [second]])
    assert [i["thumbnail_url"] for i in stored.review_media_items] == [_IMG_2]


@pytest.mark.asyncio
async def test_sync_removed_google_media_disappears(db_session):
    first = _review_with(media=[{"thumbnailUrl": _IMG_1}, {"thumbnailUrl": _IMG_2}])
    second = _review_with(update_time="2026-08-02T00:00:00Z")  # reviewer removed every photo
    stored, _, _ = await _sync(db_session, [[first], [second]])
    assert stored.review_media_items == []


@pytest.mark.asyncio
async def test_sync_caps_excessive_media_count(db_session):
    media = [{"thumbnailUrl": f"https://lh3.googleusercontent.com/p/img{n}"} for n in range(MAX_REVIEW_MEDIA_ITEMS + 10)]
    stored, _, _ = await _sync(db_session, [[_review_with(media=media)]])
    assert len(stored.review_media_items) == MAX_REVIEW_MEDIA_ITEMS


@pytest.mark.asyncio
async def test_sync_overlong_media_urls_never_break_the_sync(db_session):
    """Over-long URLs are dropped at normalization, so they can neither
    overflow a column nor fail the location's sync."""
    too_long = "https://lh3.googleusercontent.com/" + "a" * 5000
    media = [{"thumbnailUrl": too_long}, {"thumbnailUrl": _IMG_1, "thumbnailLabel": "L" * 5000}]
    reviewer = {"displayName": "Jane D.", "isAnonymous": False, "profilePhotoUrl": too_long}
    client = FakeGoogleBusinessProfileClient()
    sync_service, location, account, review_repo, _events, client = await _setup(db_session, google_client=client)
    client.review_pages[_LOCATION_RESOURCE] = [{"reviews": [_review_with(media=media, reviewer=reviewer)]}]
    result = await sync_service.sync_location(location=location, account=account)
    assert result.status.value == "OK"
    stored = await review_repo.get_by_location_and_google_id(location.id, "rev-1")
    assert [i["thumbnail_url"] for i in stored.review_media_items] == [_IMG_1]
    assert len(stored.review_media_items[0]["label"]) == MAX_REVIEW_MEDIA_LABEL_LENGTH
    assert stored.reviewer_profile_photo_url is None


# ----------------------------------------------------------------------
# Reviewer profile photo
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_sync_non_anonymous_reviewer_photo_is_stored(db_session):
    reviewer = {"displayName": "Jane D.", "isAnonymous": False, "profilePhotoUrl": _PHOTO}
    stored, _, _ = await _sync(db_session, [[_review_with(reviewer=reviewer)]])
    assert stored.reviewer_profile_photo_url == _PHOTO
    assert stored.reviewer_anonymous is False


@pytest.mark.asyncio
async def test_sync_anonymous_reviewer_photo_is_never_stored(db_session):
    reviewer = {"displayName": "A Google User", "isAnonymous": True, "profilePhotoUrl": _PHOTO}
    stored, _, _ = await _sync(db_session, [[_review_with(reviewer=reviewer)]])
    assert stored.reviewer_profile_photo_url is None
    assert stored.reviewer_anonymous is True


@pytest.mark.asyncio
async def test_sync_reviewer_turning_anonymous_clears_previously_stored_photo(db_session):
    named = {"displayName": "Jane D.", "isAnonymous": False, "profilePhotoUrl": _PHOTO}
    anonymous = {"displayName": "A Google User", "isAnonymous": True, "profilePhotoUrl": _PHOTO}
    stored, _, _ = await _sync(
        db_session,
        [[_review_with(reviewer=named)], [_review_with(reviewer=anonymous, update_time="2026-08-02T00:00:00Z")]],
    )
    assert stored.reviewer_profile_photo_url is None


@pytest.mark.asyncio
async def test_sync_reviewer_without_photo_field_stores_none(db_session):
    stored, _, _ = await _sync(db_session, [[_review_with()]])  # default fixture reviewer has no photo
    assert stored.reviewer_profile_photo_url is None


# ----------------------------------------------------------------------
# Retention: media lives and dies with the review row
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_expired_review_deletion_removes_its_media(db_session):
    stored, location, review_repo = await _sync(
        db_session, [[_review_with(media=[{"thumbnailUrl": _IMG_1}, {"thumbnailUrl": _IMG_2}])]]
    )
    review_id = stored.id
    assert stored.review_media_items

    stored.content_retention_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await db_session.flush()
    deleted = await review_repo.delete_expired_reviews(now=datetime.now(timezone.utc))
    assert deleted == 1

    # The row — and with it the media — is physically gone; there is no
    # separate table or column left holding it.
    remaining = await db_session.scalar(text("select count(*) from gmb.gmb_reviews where id = :id"), {"id": review_id})
    assert remaining == 0
    assert await review_repo.get_by_location_and_google_id(location.id, "rev-1") is None


@pytest.mark.asyncio
async def test_unexpired_review_keeps_its_media_through_the_sweep(db_session):
    stored, _, review_repo = await _sync(db_session, [[_review_with(media=[{"thumbnailUrl": _IMG_1}])]])
    assert await review_repo.delete_expired_reviews(now=datetime.now(timezone.utc)) == 0
    assert stored.review_media_items


@pytest.mark.asyncio
async def test_expired_but_unswept_review_is_not_served(db_session):
    """Between expiry and the retention sweep the row still exists; the read
    path must not serve its Content (media included) in that gap."""
    stored, location, review_repo = await _sync(db_session, [[_review_with(media=[{"thumbnailUrl": _IMG_1}])]])
    user_id = (await GmbLocationRepository(db_session).get_by_id(location.id)).gmb_account_id
    account_user_id = await db_session.scalar(
        text("select user_id from gmb.gmb_accounts where id = :id"), {"id": user_id}
    )
    service = ReviewQueryService(
        location_repo=GmbLocationRepository(db_session),
        review_repo=review_repo,
        account_repo=GmbAccountRepository(db_session),
        attempt_repo=GmbReplyGenerationAttemptRepository(db_session),
    )

    fetched, _current_attempt = await service.get(user_id=account_user_id, review_id=stored.id)
    assert fetched.review_media_items
    reviews, total, _current_attempts = await service.list_for_location(
        user_id=account_user_id, location_id=location.id, offset=0, limit=10
    )
    assert total == 1 and reviews[0].review_media_items

    stored.content_retention_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await db_session.flush()

    with pytest.raises(NotFoundException):
        await service.get(user_id=account_user_id, review_id=stored.id)
    reviews, total, _current_attempts = await service.list_for_location(
        user_id=account_user_id, location_id=location.id, offset=0, limit=10
    )
    assert reviews == [] and total == 0
