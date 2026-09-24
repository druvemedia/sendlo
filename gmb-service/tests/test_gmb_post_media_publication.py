"""GMB-10E: publishing a post's generated thumbnail as `LocalPost.media[]`.

No network: Google is `FakeGoogleBusinessProfileClient` (service level) or a
`respx`-mocked transport (client level); object storage is the in-memory
`FakeMinio` (`tests/image_test_utils.py`). The real Nginx -> MinIO -> HTTP GET
path is proven separately in `test_gmb_post_media_nginx_integration.py`.
"""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx

from app.core.config import Settings, get_settings
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_post_generation_attempt_repository import (
    GmbPostGenerationAttemptRepository,
)
from app.schemas.post import GmbPostResponse
from app.services.gmb_post_publishing_service import GmbPostPublishingService
from app.services.google_client import (
    GoogleBusinessProfileClient,
    GoogleInvalidRequestError,
    GoogleRateLimitedError,
)
from app.services.image.media_eligibility import (
    GOOGLE_PHOTO_MIN_BYTES,
    public_base_is_google_fetchable,
    resolve_thumbnail_media,
)
from sendlo_shared.exceptions import ConflictException, ExternalServiceException
from tests.fake_google_client import FakeGoogleBusinessProfileClient, invalid_request
from tests.image_test_utils import make_image, make_store, new_logo_key, settings_with
from tests.test_gmb_post_publishing_service import (
    _approved_post,
    _make_publishing_service,
)

pytestmark = pytest.mark.asyncio

_PUBLIC_BASE = "https://sendlo.one/gmb-post-images"
_JPEG_BYTES = make_image(1200, 800)  # noisy => far above Google's 10,240-byte floor


def _settings(**overrides) -> Settings:
    return settings_with(gmb_post_image_public_base_url=_PUBLIC_BASE, **overrides)


async def _seed_thumbnail(post, fake, store, *, data: bytes = _JPEG_BYTES, width=1200, height=800):
    """Give `post` a SUCCEEDED thumbnail exactly as the 10D pipeline records
    one: deterministic key, object in the public bucket, metadata on the row."""
    key = store.key_for(post.id)
    await store.upload_thumbnail(key=key, data=data)
    post.image_status = "SUCCEEDED"
    post.image_object_key = key
    post.image_content_type = "image/jpeg"
    post.image_width, post.image_height, post.image_size_bytes = width, height, len(data)
    return key


def _publisher(db, *, client, store, settings=None) -> GmbPostPublishingService:
    base = _make_publishing_service(db, client=client)
    return GmbPostPublishingService(
        db=db,
        settings=settings or _settings(),
        redis_client=base._redis,
        location_repo=base._locations,
        context_repo=base._contexts,
        account_repo=base._accounts,
        attempt_repo=base._attempts,
        oauth_service=base._oauth,
        google_client=client,
        image_store=store,
    )


async def _reload(db, post_id, owner_id):
    return await GmbPostGenerationAttemptRepository(db).get_owned_by_user(post_id=post_id, user_id=owner_id)


async def _ready(db, *, seed_image=True, settings=None, client=None):
    owner_id = uuid.uuid4()
    client = client or FakeGoogleBusinessProfileClient()
    _svc, post, client = await _approved_post(db, owner_id, client=client)
    store, fake = make_store(settings or _settings())
    if seed_image:
        await _seed_thumbnail(post, fake, store)
        await db.commit()
    publisher = _publisher(db, client=client, store=store, settings=settings or _settings())
    return owner_id, post, client, store, fake, publisher


def _sent(client):
    return client.create_local_post_call_log[-1][1]


# ----------------------------------------------------------------------
# Eligibility (pure)
# ----------------------------------------------------------------------
def _post_row(store, **overrides):
    pid = uuid.uuid4()
    row = SimpleNamespace(
        id=pid, image_status="SUCCEEDED", image_object_key=store.key_for(pid),
        image_content_type="image/jpeg", image_width=1200, image_height=800,
        image_size_bytes=len(_JPEG_BYTES),
    )
    for k, v in overrides.items():
        setattr(row, k, v)
    return row


async def test_eligible_thumbnail_becomes_a_single_photo_media_item_with_derived_url():
    settings = _settings()
    store, fake = make_store(settings)
    row = _post_row(store)
    await store.upload_thumbnail(key=row.image_object_key, data=_JPEG_BYTES)

    decision = await resolve_thumbnail_media(row, store=store, settings=settings)

    assert decision.media == [
        {"mediaFormat": "PHOTO", "sourceUrl": f"{_PUBLIC_BASE}/{row.image_object_key}"}
    ]
    # the URL is derived through the 10D storage abstraction, not re-built
    assert decision.media[0]["sourceUrl"] == store.public_url(row.image_object_key)
    assert set(decision.media[0]) == {"mediaFormat", "sourceUrl"}  # no dataRef, no association


@pytest.mark.parametrize("status", [None, "SKIPPED", "PENDING", "FAILED", "EXPIRED"])
async def test_only_succeeded_images_are_eligible(status):
    settings = _settings()
    store, fake = make_store(settings)
    row = _post_row(store, image_status=status)
    await store.upload_thumbnail(key=row.image_object_key, data=_JPEG_BYTES)
    decision = await resolve_thumbnail_media(row, store=store, settings=settings)
    assert decision.media is None and decision.text_only_status == "TEXT_ONLY_NO_IMAGE"


async def test_no_store_means_text_only():
    row = SimpleNamespace(id=uuid.uuid4(), image_status="SUCCEEDED")
    assert (await resolve_thumbnail_media(row, store=None, settings=_settings())).media is None


async def test_missing_object_is_text_only_not_an_error():
    settings = _settings()
    store, fake = make_store(settings)
    row = _post_row(store)  # object never uploaded
    decision = await resolve_thumbnail_media(row, store=store, settings=settings)
    assert decision.media is None and decision.text_only_status == "TEXT_ONLY_OBJECT_MISSING"


async def test_object_that_differs_from_the_recorded_thumbnail_is_not_published():
    settings = _settings()
    store, fake = make_store(settings)
    row = _post_row(store)
    await store.upload_thumbnail(key=row.image_object_key, data=_JPEG_BYTES + b"x")  # size drift
    assert (await resolve_thumbnail_media(row, store=store, settings=settings)).media is None
    fake.content_types[row.image_object_key] = "image/png"
    row.image_size_bytes = len(_JPEG_BYTES) + 1
    assert (await resolve_thumbnail_media(row, store=store, settings=settings)).media is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"image_content_type": "image/png"},
        {"image_content_type": None},
        {"image_width": 240, "image_height": 800},          # short edge < 250
        {"image_width": None},
        {"image_size_bytes": GOOGLE_PHOTO_MIN_BYTES - 1},   # < Google's 10,240 floor
        {"image_size_bytes": 5 * 1024 * 1024 + 1},          # > Sendlo's ceiling
    ],
)
async def test_google_media_requirements_are_enforced(overrides):
    settings = _settings()
    store, fake = make_store(settings)
    row = _post_row(store, **overrides)
    await store.upload_thumbnail(key=row.image_object_key, data=_JPEG_BYTES)
    decision = await resolve_thumbnail_media(row, store=store, settings=settings)
    assert decision.media is None and decision.text_only_status == "TEXT_ONLY_INELIGIBLE"


async def test_private_logo_key_can_never_become_a_source_url():
    settings = _settings()
    store, fake = make_store(settings)
    logo_key = new_logo_key()
    await store.upload_logo(key=logo_key, data=b"\x89PNG-private")
    row = _post_row(store, image_object_key=logo_key)
    decision = await resolve_thumbnail_media(row, store=store, settings=settings)
    assert decision.media is None
    assert logo_key not in json.dumps(decision.__dict__, default=str)


@pytest.mark.parametrize(
    "make_key",
    [
        lambda store: store.key_for(uuid.uuid4()),                  # another attempt's image
        lambda store: "thumbnails/../gmb-logos/x.png",              # traversal
        lambda store: "https://evil.example/x.jpg",                 # external URL
        lambda store: "raw/provider-output.jpg",                    # not the final thumbnail
        lambda store: "",
    ],
)
async def test_key_must_be_exactly_this_attempts_thumbnail(make_key):
    settings = _settings()
    store, fake = make_store(settings)
    row = _post_row(store)
    row.image_object_key = make_key(store)
    if row.image_object_key:
        fake.objects[row.image_object_key] = _JPEG_BYTES
        fake.content_types[row.image_object_key] = "image/jpeg"
    assert (await resolve_thumbnail_media(row, store=store, settings=settings)).media is None


@pytest.mark.parametrize(
    "url,ok",
    [
        ("https://sendlo.one/gmb-post-images", True),
        ("http://cdn.example.com/x", True),
        ("http://localhost/gmb-post-images", False),
        ("http://127.0.0.1/x", False),
        ("http://10.0.0.5/x", False),
        ("http://minio:9000/x", False),
        ("http://box.internal/x", False),
        ("ftp://sendlo.one/x", False),
        ("not a url", False),
    ],
)
async def test_public_base_must_be_google_fetchable(url, ok):
    assert public_base_is_google_fetchable(url) is ok


async def test_default_local_base_url_publishes_text_only():
    settings = settings_with()  # default http://localhost/gmb-post-images
    store, fake = make_store(settings)
    row = _post_row(store)
    await store.upload_thumbnail(key=row.image_object_key, data=_JPEG_BYTES)
    decision = await resolve_thumbnail_media(row, store=store, settings=settings)
    assert decision.media is None and decision.text_only_status == "TEXT_ONLY_INELIGIBLE"


# ----------------------------------------------------------------------
# Publishing payload
# ----------------------------------------------------------------------
async def test_publish_sends_media_and_leaves_every_other_field_unchanged(db_session):
    owner_id, post, client, store, fake, publisher = await _ready(db_session)

    published = await publisher.publish(user_id=owner_id, post_id=post.id)

    sent = _sent(client)
    assert sent["media"] == [{"mediaFormat": "PHOTO", "sourceUrl": store.public_url(post.image_object_key)}]
    assert {k: v for k, v in sent.items() if k != "media"} == {
        "languageCode": "en", "summary": post.approved_body, "topicType": "STANDARD",
    }
    assert published.workflow_status == "PUBLISHED"
    assert published.google_media_status == "ATTACHED"
    assert published.google_create_started_at is None
    assert "scheduledTime" not in sent and "locationAssociation" not in str(sent)


async def test_text_only_publish_is_unchanged_when_there_is_no_image(db_session):
    owner_id, post, client, store, fake, publisher = await _ready(db_session, seed_image=False)
    published = await publisher.publish(user_id=owner_id, post_id=post.id)
    assert "media" not in _sent(client)
    assert published.workflow_status == "PUBLISHED"
    assert published.google_media_status == "TEXT_ONLY_NO_IMAGE"


async def test_publisher_without_an_image_store_is_the_pre_10e_behaviour(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    svc, post, client = await _approved_post(db_session, owner_id, client=client)
    published = await svc.publish(user_id=owner_id, post_id=post.id)
    assert "media" not in _sent(client) and published.workflow_status == "PUBLISHED"


@pytest.mark.parametrize("status", ["FAILED", "PENDING", "EXPIRED", "SKIPPED", None])
async def test_non_succeeded_images_never_block_or_fail_the_post(db_session, status):
    owner_id, post, client, store, fake, publisher = await _ready(db_session)
    post.image_status = status
    await db_session.commit()

    published = await publisher.publish(user_id=owner_id, post_id=post.id)

    assert published.workflow_status == "PUBLISHED"
    assert "media" not in _sent(client)


async def test_missing_object_publishes_text_only_and_records_why(db_session):
    owner_id, post, client, store, fake, publisher = await _ready(db_session)
    fake.objects.pop(post.image_object_key)

    published = await publisher.publish(user_id=owner_id, post_id=post.id)

    assert published.workflow_status == "PUBLISHED" and "media" not in _sent(client)
    assert published.google_media_status == "TEXT_ONLY_OBJECT_MISSING"


async def test_other_attempts_image_is_never_published(db_session):
    owner_id, post, client, store, fake, publisher = await _ready(db_session)
    foreign = store.key_for(uuid.uuid4())
    fake.objects[foreign] = _JPEG_BYTES
    fake.content_types[foreign] = "image/jpeg"
    post.image_object_key = foreign
    await db_session.commit()

    await publisher.publish(user_id=owner_id, post_id=post.id)

    assert "media" not in _sent(client)


async def test_private_logo_never_reaches_the_google_payload(db_session):
    owner_id, post, client, store, fake, publisher = await _ready(db_session)
    logo_key = new_logo_key()
    await store.upload_logo(key=logo_key, data=b"\x89PNG-private-logo")
    post.image_object_key = logo_key
    await db_session.commit()

    await publisher.publish(user_id=owner_id, post_id=post.id)

    assert "media" not in _sent(client)
    assert logo_key not in json.dumps(client.create_local_post_call_log, default=str)


async def test_publishing_never_touches_object_storage_writes(db_session):
    owner_id, post, client, store, fake, publisher = await _ready(db_session)
    uploads_before, deleted_before, logo_uploads = fake.uploads, list(fake.deleted), fake.logos.uploads

    await publisher.publish(user_id=owner_id, post_id=post.id)

    assert (fake.uploads, fake.deleted, fake.logos.uploads) == (uploads_before, deleted_before, logo_uploads)
    assert fake.logos.deleted == []


# ----------------------------------------------------------------------
# Google response verification
# ----------------------------------------------------------------------
async def test_googles_hosted_copy_url_is_not_compared_with_source_url(db_session):
    owner_id, post, client, store, fake, publisher = await _ready(db_session)
    published = await publisher.publish(user_id=owner_id, post_id=post.id)
    # the fake echoes a googleusercontent URL, never our sourceUrl -> still ATTACHED
    assert published.google_media_status == "ATTACHED"


async def test_success_without_a_media_item_is_recorded_unconfirmed_not_failed(db_session):
    owner_id, post, client, store, fake, publisher = await _ready(db_session)
    location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    loc = location.google_location_resource
    client.create_local_post_queue[loc] = [
        {"name": f"{loc}/localPosts/p1", "summary": post.approved_body, "state": "LIVE", "topicType": "STANDARD"}
    ]
    published = await publisher.publish(user_id=owner_id, post_id=post.id)
    assert published.workflow_status == "PUBLISHED"
    assert published.google_media_status == "UNCONFIRMED"


async def test_response_for_a_foreign_location_is_never_trusted(db_session):
    owner_id, post, client, store, fake, publisher = await _ready(db_session)
    location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    client.create_local_post_queue[location.google_location_resource] = [
        {"name": "accounts/999/locations/888/localPosts/x", "summary": post.approved_body, "state": "LIVE"}
    ]
    with pytest.raises(ExternalServiceException):
        await publisher.publish(user_id=owner_id, post_id=post.id)
    row = await _reload(db_session, post.id, owner_id)
    assert row.workflow_status == "PUBLISH_UNKNOWN"
    assert row.google_post_resource_id is None  # the foreign resource was NOT persisted


async def test_reconcile_of_a_published_post_records_media_status(db_session):
    owner_id, post, client, store, fake, publisher = await _ready(db_session)
    location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    loc = location.google_location_resource
    # Google created the post (with media) but the first verification failed
    client.create_local_post_queue[loc] = [
        {"name": f"{loc}/localPosts/p9", "summary": "different", "state": "LIVE"}
    ]
    with pytest.raises(ExternalServiceException):
        await publisher.publish(user_id=owner_id, post_id=post.id)
    row = await _reload(db_session, post.id, owner_id)
    assert row.workflow_status == "PUBLISH_FAILED" and row.google_post_resource_id.endswith("/p9")
    calls = client.create_local_post_calls

    client.get_local_post = _stub_get(row.google_post_resource_id, post.approved_body, with_media=True)
    published = await publisher.publish(user_id=owner_id, post_id=post.id)

    assert published.workflow_status == "PUBLISHED"
    assert published.google_media_status == "ATTACHED"
    assert client.create_local_post_calls == calls  # reconciled by GET, never a second create


def _stub_get(name, summary, *, with_media):
    async def _get(*, access_token, post_resource):  # noqa: ARG001
        item = {"name": name, "summary": summary, "state": "LIVE"}
        if with_media:
            item["media"] = [{"mediaFormat": "PHOTO", "googleUrl": "https://lh3.googleusercontent.com/x"}]
        return item

    return _get


# ----------------------------------------------------------------------
# Failure semantics + idempotency
# ----------------------------------------------------------------------
async def _queue(db, post, client, *errors):
    location = await GmbLocationRepository(db).get_by_id(post.gmb_location_id)
    client.create_local_post_queue[location.google_location_resource] = list(errors)


@pytest.mark.parametrize("status", [400, 422])
@pytest.mark.parametrize("fields", [("media[0].source_url",), ("localPost.media[0].sourceUrl",), ("media",)])
async def test_media_specific_rejection_retries_exactly_once_text_only(db_session, status, fields):
    owner_id, post, client, store, fake, publisher = await _ready(db_session)
    await _queue(db_session, post, client, invalid_request(status=status, fields=fields))
    image_before = (post.image_status, post.image_object_key, post.image_size_bytes, fake.uploads, dict(fake.objects))

    published = await publisher.publish(user_id=owner_id, post_id=post.id)

    assert published.workflow_status == "PUBLISHED"
    assert published.google_media_status == "TEXT_ONLY_MEDIA_REJECTED"
    assert client.create_local_post_calls == 2  # one media attempt + one text-only fallback, never more
    first, second = (c[1] for c in client.create_local_post_call_log)
    assert first["media"] == [{"mediaFormat": "PHOTO", "sourceUrl": store.public_url(post.image_object_key)}]
    assert "media" not in second
    # nothing else silently changed between the two requests
    assert second == {k: v for k, v in first.items() if k != "media"}
    assert second["summary"] == post.approved_body and second["topicType"] == "STANDARD"
    assert second["languageCode"] == first["languageCode"]
    # image integrity: same object, same status, nothing regenerated or deleted
    assert (published.image_status, published.image_object_key, published.image_size_bytes,
            fake.uploads, dict(fake.objects)) == image_before
    assert published.image_status == "SUCCEEDED" and fake.deleted == [] and fake.logos.deleted == []


async def test_media_rejection_whose_text_only_retry_also_fails_keeps_existing_semantics(db_session):
    owner_id, post, client, store, fake, publisher = await _ready(db_session)
    await _queue(
        db_session, post, client,
        invalid_request(fields=("media[0].source_url",)),
        invalid_request(fields=("summary",)),
    )
    with pytest.raises(ExternalServiceException):
        await publisher.publish(user_id=owner_id, post_id=post.id)
    row = await _reload(db_session, post.id, owner_id)
    assert row.workflow_status == "PUBLISH_FAILED"  # definitive, retryable
    assert row.google_create_started_at is None
    assert row.google_media_status is None  # never reports a fallback that did not succeed
    assert client.create_local_post_calls == 2  # no third create
    assert row.image_status == "SUCCEEDED" and fake.deleted == []


async def test_media_rejection_then_ambiguous_fallback_is_unknown_not_retried(db_session):
    owner_id, post, client, store, fake, publisher = await _ready(db_session)
    await _queue(
        db_session, post, client,
        invalid_request(fields=("media[0].source_url",)),
        ExternalServiceException("Google localPosts.create failed: timed out"),
    )
    with pytest.raises(ExternalServiceException):
        await publisher.publish(user_id=owner_id, post_id=post.id)
    assert (await _reload(db_session, post.id, owner_id)).workflow_status == "PUBLISH_UNKNOWN"
    assert client.create_local_post_calls == 2
    with pytest.raises(ConflictException):
        await publisher.publish(user_id=owner_id, post_id=post.id)
    assert client.create_local_post_calls == 2


@pytest.mark.parametrize("status", [400, 422])
@pytest.mark.parametrize(
    "fields,message",
    [
        (("summary",), "summary too long"),
        (("call_to_action.url",), "invalid url"),
        (("callToAction.actionType",), "unsupported action"),
        (("topic_type",), "unsupported topicType"),
        (("language_code",), "invalid language"),
        ((), "Invalid request"),                                       # generic, no field info
        ((), "media is fine but the request is invalid"),              # coincidental 'media' text
        ((), "media[0].sourceUrl"),                                    # path only in prose, not structured
        (("media[0].source_url", "summary"), "media and summary"),     # mixed: image is not the only cause
    ],
)
async def test_non_media_rejection_never_removes_the_image_or_retries(db_session, status, fields, message):
    owner_id, post, client, store, fake, publisher = await _ready(db_session)
    await _queue(db_session, post, client, invalid_request(status=status, fields=fields, message=message))

    with pytest.raises(ExternalServiceException):
        await publisher.publish(user_id=owner_id, post_id=post.id)

    row = await _reload(db_session, post.id, owner_id)
    assert row.workflow_status == "PUBLISH_FAILED" and row.google_media_status is None
    assert client.create_local_post_calls == 1  # exactly one attempt ...
    assert client.create_local_post_call_log[0][1]["media"][0]["sourceUrl"] == store.public_url(post.image_object_key)  # ... with media
    assert row.image_status == "SUCCEEDED" and row.image_object_key == store.key_for(post.id)
    assert fake.deleted == [] and fake.objects[row.image_object_key] == _JPEG_BYTES

    # the owner's retry re-sends the SAME media URL
    published = await publisher.publish(user_id=owner_id, post_id=post.id)
    assert published.google_media_status == "ATTACHED"
    assert client.create_local_post_call_log[0][1]["media"] == client.create_local_post_call_log[1][1]["media"]


@pytest.mark.parametrize("status", [400, 422])
@pytest.mark.parametrize("fields", [(), ("media[0].source_url",), ("summary",)])
async def test_invalid_request_without_media_is_a_definitive_retryable_failure(db_session, status, fields):
    owner_id, post, client, store, fake, publisher = await _ready(db_session, seed_image=False)
    await _queue(db_session, post, client, invalid_request(status=status, fields=fields))

    with pytest.raises(ExternalServiceException):
        await publisher.publish(user_id=owner_id, post_id=post.id)

    row = await _reload(db_session, post.id, owner_id)
    assert row.workflow_status == "PUBLISH_FAILED" and row.google_create_started_at is None
    assert client.create_local_post_calls == 1  # no pointless second attempt
    again = await publisher.publish(user_id=owner_id, post_id=post.id)  # retryable
    assert again.workflow_status == "PUBLISHED"


@pytest.mark.parametrize(
    "error",
    [
        ExternalServiceException("Google localPosts.create failed: timed out"),
        ExternalServiceException("Google localPosts.create failed: connection reset by peer"),
        ExternalServiceException("Google API request failed (status=500): Internal error"),
        ExternalServiceException("Google API request failed (status=503): Service unavailable"),
    ],
)
async def test_ambiguous_outcomes_never_drop_the_media(db_session, error):
    owner_id, post, client, store, fake, publisher = await _ready(db_session)
    await _queue(db_session, post, client, error)
    with pytest.raises(ExternalServiceException):
        await publisher.publish(user_id=owner_id, post_id=post.id)
    assert (await _reload(db_session, post.id, owner_id)).workflow_status == "PUBLISH_UNKNOWN"
    assert client.create_local_post_calls == 1 and "media" in _sent(client)  # no text-only retry


@pytest.mark.parametrize("error_cls_name", ["GooglePermissionDeniedError", "GoogleResourceNotFoundError"])
async def test_403_and_404_fail_definitively_and_keep_the_media_for_the_retry(db_session, error_cls_name):
    from app.services import google_client as gc

    owner_id, post, client, store, fake, publisher = await _ready(db_session)
    await _queue(db_session, post, client, getattr(gc, error_cls_name)("denied"))
    with pytest.raises(ExternalServiceException):
        await publisher.publish(user_id=owner_id, post_id=post.id)
    assert (await _reload(db_session, post.id, owner_id)).workflow_status == "PUBLISH_FAILED"
    assert client.create_local_post_calls == 1 and "media" in _sent(client)
    published = await publisher.publish(user_id=owner_id, post_id=post.id)
    assert published.google_media_status == "ATTACHED"
    assert client.create_local_post_call_log[0][1]["media"] == client.create_local_post_call_log[1][1]["media"]


async def test_401_forces_one_refresh_and_resends_the_same_media(db_session):
    from app.services.google_client import GoogleAuthExpiredError

    owner_id, post, client, store, fake, publisher = await _ready(db_session)
    await _queue(db_session, post, client, GoogleAuthExpiredError("401"))
    published = await publisher.publish(user_id=owner_id, post_id=post.id)
    assert published.workflow_status == "PUBLISHED" and published.google_media_status == "ATTACHED"
    assert client.create_local_post_calls == 2
    assert client.create_local_post_call_log[0][1]["media"] == client.create_local_post_call_log[1][1]["media"]


async def test_transient_failure_after_media_is_unknown_and_blocks_a_blind_second_create(db_session):
    owner_id, post, client, store, fake, publisher = await _ready(db_session)
    location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    client.create_local_post_queue[location.google_location_resource] = [
        ExternalServiceException("Google localPosts.create failed: timed out")
    ]
    with pytest.raises(ExternalServiceException):
        await publisher.publish(user_id=owner_id, post_id=post.id)
    assert (await _reload(db_session, post.id, owner_id)).workflow_status == "PUBLISH_UNKNOWN"

    with pytest.raises(ConflictException):
        await publisher.publish(user_id=owner_id, post_id=post.id)
    assert client.create_local_post_calls == 1


async def test_rate_limit_is_definitive_and_the_retry_reuses_the_same_stored_image(db_session):
    owner_id, post, client, store, fake, publisher = await _ready(db_session)
    location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    client.create_local_post_queue[location.google_location_resource] = [GoogleRateLimitedError("quota")]
    uploads = fake.uploads
    with pytest.raises(ExternalServiceException):
        await publisher.publish(user_id=owner_id, post_id=post.id)
    assert (await _reload(db_session, post.id, owner_id)).workflow_status == "PUBLISH_FAILED"

    published = await publisher.publish(user_id=owner_id, post_id=post.id)

    assert published.google_media_status == "ATTACHED"
    first, second = (c[1]["media"] for c in client.create_local_post_call_log)
    assert first == second  # same object, same URL
    assert fake.uploads == uploads  # never regenerated


class _CrashAfterAccept(FakeGoogleBusinessProfileClient):
    """Google accepts the create, then the process dies before Sendlo records
    anything (a `BaseException` is not caught by the service's handlers)."""

    async def create_local_post(self, **kwargs):
        await super().create_local_post(**kwargs)
        raise KeyboardInterrupt("process died")


async def test_crash_after_google_accepted_is_never_blindly_recreated(db_session):
    owner_id = uuid.uuid4()
    crashing = _CrashAfterAccept()
    _svc, post, crashing = await _approved_post(db_session, owner_id, client=crashing)
    store, fake = make_store(_settings())
    await _seed_thumbnail(post, fake, store)
    await db_session.commit()
    publisher = _publisher(db_session, client=crashing, store=store)

    with pytest.raises(KeyboardInterrupt):
        await publisher.publish(user_id=owner_id, post_id=post.id)
    row = await _reload(db_session, post.id, owner_id)
    assert row.google_create_started_at is not None and row.google_post_resource_id is None
    assert row.workflow_status == "APPROVED"  # crash: nothing was recorded

    # a restarted worker / the owner clicking Publish again
    with pytest.raises(ExternalServiceException):
        await publisher.publish(user_id=owner_id, post_id=post.id)
    row = await _reload(db_session, post.id, owner_id)
    assert row.workflow_status == "PUBLISH_UNKNOWN"
    assert crashing.create_local_post_calls == 1  # NO second create
    with pytest.raises(ConflictException):
        await publisher.publish(user_id=owner_id, post_id=post.id)
    assert crashing.create_local_post_calls == 1


async def test_marker_is_committed_before_google_is_called(db_session):
    owner_id, post, client, store, fake, publisher = await _ready(db_session)
    seen = {}
    original = client.create_local_post

    async def spy(**kwargs):
        seen["marker"] = (await _reload(db_session, post.id, owner_id)).google_create_started_at
        return await original(**kwargs)

    client.create_local_post = spy
    await publisher.publish(user_id=owner_id, post_id=post.id)
    assert seen["marker"] is not None


async def test_owner_edit_is_the_recovery_and_clears_the_marker_and_media_status(db_session):
    owner_id = uuid.uuid4()
    crashing = _CrashAfterAccept()
    _svc, post, crashing = await _approved_post(db_session, owner_id, client=crashing)
    publisher = _publisher(db_session, client=crashing, store=make_store(_settings())[0])
    with pytest.raises(KeyboardInterrupt):
        await publisher.publish(user_id=owner_id, post_id=post.id)
    with pytest.raises(ExternalServiceException):
        await publisher.publish(user_id=owner_id, post_id=post.id)

    edited = await publisher.edit(user_id=owner_id, post_id=post.id, title="t", body="A new body.", cta_text=None)

    assert edited.workflow_status == "EDITED"
    assert edited.google_create_started_at is None and edited.google_media_status is None


# ----------------------------------------------------------------------
# API surface
# ----------------------------------------------------------------------
async def test_response_exposes_media_status_but_never_key_bucket_or_logo(db_session):
    owner_id, post, client, store, fake, publisher = await _ready(db_session)
    published = await publisher.publish(user_id=owner_id, post_id=post.id)

    dumped = GmbPostResponse.model_validate(published).model_dump(mode="json")

    assert dumped["google_media_status"] == "ATTACHED"
    assert dumped["image_status"] == "SUCCEEDED" and dumped["image_url"]
    blob = json.dumps(dumped)
    for secret in ("image_object_key", "gmb-logos", "google_create_started_at", "access_token", "minio"):
        assert secret not in blob


# ----------------------------------------------------------------------
# Google client (HTTP level)
# ----------------------------------------------------------------------
_BASE = "https://mybusiness.googleapis.com/v4"
_LOC = "accounts/1/locations/2"


def _client() -> GoogleBusinessProfileClient:
    return GoogleBusinessProfileClient(Settings(GMB_REVIEWS_BASE_URL=_BASE))


@respx.mock
async def test_client_sends_media_verbatim():
    route = respx.post(f"{_BASE}/{_LOC}/localPosts").mock(
        return_value=httpx.Response(200, json={"name": f"{_LOC}/localPosts/1", "state": "LIVE"})
    )
    post = {
        "languageCode": "en", "summary": "s", "topicType": "STANDARD",
        "media": [{"mediaFormat": "PHOTO", "sourceUrl": f"{_PUBLIC_BASE}/thumbnails/{'a' * 40}.jpg"}],
    }
    c = _client()
    await c.create_local_post(access_token="tok", location_resource=_LOC, post=post)
    assert json.loads(route.calls.last.request.content) == post
    await c.close()


@respx.mock
@pytest.mark.parametrize("status", [400, 422])
async def test_client_classifies_invalid_request_on_create(status):
    respx.post(f"{_BASE}/{_LOC}/localPosts").mock(
        return_value=httpx.Response(status, json={"error": {"message": "media rejected", "status": "INVALID_ARGUMENT"}})
    )
    c = _client()
    with pytest.raises(GoogleInvalidRequestError):
        await c.create_local_post(access_token="tok", location_resource=_LOC, post={"summary": "s"})
    await c.close()


@respx.mock
@pytest.mark.parametrize("status", [500, 502, 503])
async def test_client_leaves_5xx_ambiguous(status):
    respx.post(f"{_BASE}/{_LOC}/localPosts").mock(return_value=httpx.Response(status, json={}))
    c = _client()
    with pytest.raises(ExternalServiceException) as exc:
        await c.create_local_post(access_token="tok", location_resource=_LOC, post={"summary": "s"})
    assert not isinstance(exc.value, GoogleInvalidRequestError)
    await c.close()


@respx.mock
async def test_client_429_stays_rate_limited_and_error_never_leaks_the_token():
    respx.post(f"{_BASE}/{_LOC}/localPosts").mock(return_value=httpx.Response(429, json={}))
    c = _client()
    with pytest.raises(GoogleRateLimitedError) as exc:
        await c.create_local_post(access_token="super-secret-token", location_resource=_LOC, post={"summary": "s"})
    assert "super-secret-token" not in str(exc.value)
    await c.close()


@respx.mock
async def test_invalid_request_classification_is_opt_in_other_calls_unchanged():
    """Only `create_local_post` opts in — a 400 elsewhere behaves as before."""
    respx.get(f"{_BASE}/{_LOC}/localPosts/1").mock(return_value=httpx.Response(400, json={}))
    c = _client()
    with pytest.raises(ExternalServiceException) as exc:
        await c.get_local_post(access_token="tok", post_resource=f"{_LOC}/localPosts/1")
    assert not isinstance(exc.value, GoogleInvalidRequestError)
    await c.close()


def _error_body(status, *, field_violations=None, message="Request contains an invalid argument.", details=None):
    error = {"code": status, "message": message, "status": "INVALID_ARGUMENT"}
    if field_violations is not None:
        error["details"] = [
            {"@type": "type.googleapis.com/google.rpc.BadRequest",
             "fieldViolations": [{"field": f, "description": "secret-ish description"} for f in field_violations]}
        ]
    elif details is not None:
        error["details"] = details
    return {"error": error}


@respx.mock
@pytest.mark.parametrize("status", [400, 422])
@pytest.mark.parametrize(
    "body,expected_paths,is_media",
    [
        (_error_body(400, field_violations=["media[0].source_url"]), ("media[0].source_url",), True),
        (_error_body(400, field_violations=["local_post.media[0].source_url"]), ("local_post.media[0].source_url",), True),
        (_error_body(400, field_violations=["media[0].source_url", "media[1].media_format"]), ("media[0].source_url", "media[1].media_format"), True),
        (_error_body(400, field_violations=["summary"]), ("summary",), False),
        (_error_body(400, field_violations=["call_to_action.url"]), ("call_to_action.url",), False),
        (_error_body(400, field_violations=["topic_type"]), ("topic_type",), False),
        (_error_body(400, field_violations=["media[0].source_url", "summary"]), ("media[0].source_url", "summary"), False),
        (_error_body(400, field_violations=["mediaType"]), ("mediaType",), False),  # not the `media` field
        (_error_body(400, message="media could not be fetched"), (), False),         # prose only
        (_error_body(400, details=[{"@type": "x", "reason": "MEDIA_INVALID"}]), (), False),  # no field info
        ({"error": {"code": 400}}, (), False),
        ({"unexpected": True}, (), False),
        (None, (), False),  # non-JSON
    ],
)
async def test_client_extracts_only_structured_field_paths_and_classifies_media_rejection(
    status, body, expected_paths, is_media
):
    response = httpx.Response(status, json=body) if body is not None else httpx.Response(status, text="<html>bad</html>")
    respx.post(f"{_BASE}/{_LOC}/localPosts").mock(return_value=response)
    c = _client()
    with pytest.raises(GoogleInvalidRequestError) as exc:
        await c.create_local_post(access_token="tok", location_resource=_LOC, post={"summary": "s"})
    err = exc.value
    assert err.status_code == status and err.field_paths == expected_paths
    assert err.is_media_rejection is is_media
    assert "secret-ish description" not in str(err) and "secret-ish description" not in repr(err.__dict__)
    await c.close()


# ----------------------------------------------------------------------
# Nginx configuration (static) — the real HTTP proof is in the gated
# integration test.
# ----------------------------------------------------------------------
_NGINX = Path(__file__).resolve().parents[2] / "infra" / "nginx" / "conf.d" / "sendlo.conf"


async def test_nginx_exposes_only_the_thumbnail_object_shape_on_both_servers():
    text = _NGINX.read_text()
    live = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    gmb = [line for line in live if "gmb-post-images" in line and "location" in line]
    assert len(gmb) == 2  # the catch-all server and the sendlo.one server
    for line in gmb:
        assert line.strip() == 'location ~ "^/gmb-post-images/thumbnails/[0-9a-f]{40}\\.jpg$" {'
    body = "\n".join(live)
    assert "gmb-logos" not in body  # the private logo bucket is never routed
    assert body.count("limit_except GET HEAD") >= 2
    assert not re.search(r"location\s+/gmb-post-images", body)  # no bucket-root/listing route
