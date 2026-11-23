"""GMB invalid_grant fix: how publishing and photos classify token-endpoint
failures.

Two defects closed here, beyond the new 409:
  - publishing recorded ANY token-endpoint failure as `PUBLISH_UNKNOWN`
    ("a post may have been created") although the access token is obtained
    before the create request is ever sent;
  - photo upload recorded it as `CREATE_OUTCOME_UNKNOWN` for the same reason.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_post_generation_attempt_repository import GmbPostGenerationAttemptRepository
from app.services.gmb_post_publishing_service import _GOOGLE_FAILURES, GoogleActionReason
from app.services.google_client import (
    GoogleAuthExpiredError,
    GoogleOAuthConfigurationError,
    GoogleOAuthGrantInvalidError,
    GoogleOAuthTransientError,
)
from app.services.location_photo_service import (
    _google_action_error,
    _google_action_failure,
    classify_upload_failure,
)
from sendlo_shared.exceptions import ExternalServiceException
from tests.fake_google_client import FakeGoogleBusinessProfileClient
from tests.test_gmb_post_publishing_service import _approved_post, _published_post

pytestmark = pytest.mark.asyncio

_GRANT_INVALID = GoogleOAuthGrantInvalidError(grant_type="refresh_token", http_status=400, oauth_error="invalid_grant")
_TRANSIENT = GoogleOAuthTransientError("down", grant_type="refresh_token", http_status=503)
_CONFIG = GoogleOAuthConfigurationError("cfg", grant_type="refresh_token", http_status=401, oauth_error="invalid_client")


def _first_reason(exc: Exception) -> str:
    return next(reason for cls, reason, _ in _GOOGLE_FAILURES if isinstance(exc, cls))


async def _expire_account_token(db_session, post) -> None:
    location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    account = await GmbAccountRepository(db_session).get_by_id(location.gmb_account_id)
    account.token_expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    await db_session.flush()


async def _reload(db_session, post, owner_id):
    return await GmbPostGenerationAttemptRepository(db_session).get_owned_by_user(post_id=post.id, user_id=owner_id)


# ----------------------------------------------------------------------
# Live-post action failure table
# ----------------------------------------------------------------------
async def test_live_post_failure_table_maps_invalid_grant_to_google_auth_failed():
    assert _first_reason(_GRANT_INVALID) == GoogleActionReason.GOOGLE_AUTH_FAILED


async def test_live_post_failure_table_keeps_transient_and_config_as_google_unavailable():
    assert _first_reason(_TRANSIENT) == GoogleActionReason.GOOGLE_UNAVAILABLE
    assert _first_reason(_CONFIG) == GoogleActionReason.GOOGLE_UNAVAILABLE


# ----------------------------------------------------------------------
# Publish flow
# ----------------------------------------------------------------------
async def test_publish_with_dead_grant_is_publish_failed_409_and_never_calls_create(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    pub_service, post, _ = await _approved_post(db_session, owner_id, client=client)
    await _expire_account_token(db_session, post)
    client.refresh_should_fail = True

    with pytest.raises(GoogleOAuthGrantInvalidError) as exc_info:
        await pub_service.publish(user_id=owner_id, post_id=post.id)

    assert exc_info.value.status_code == 409
    assert exc_info.value.errors[0]["reason"] == "GOOGLE_AUTH_FAILED"
    assert "oauth2.googleapis.com" not in exc_info.value.message
    reloaded = await _reload(db_session, post, owner_id)
    assert reloaded.workflow_status == "PUBLISH_FAILED"  # not PUBLISH_UNKNOWN
    assert client.create_local_post_calls == 0


@pytest.mark.parametrize("refresh_error", [_TRANSIENT, _CONFIG], ids=["503", "invalid_client"])
async def test_publish_with_non_grant_token_failure_is_publish_failed_502_not_unknown(db_session, refresh_error):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    pub_service, post, _ = await _approved_post(db_session, owner_id, client=client)
    await _expire_account_token(db_session, post)
    client.refresh_error = refresh_error

    with pytest.raises(ExternalServiceException) as exc_info:
        await pub_service.publish(user_id=owner_id, post_id=post.id)

    assert exc_info.value.status_code == 502
    reloaded = await _reload(db_session, post, owner_id)
    assert reloaded.workflow_status == "PUBLISH_FAILED"
    assert client.create_local_post_calls == 0


async def test_publish_401_then_dead_grant_on_forced_refresh_is_publish_failed_409(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    pub_service, post, _ = await _approved_post(db_session, owner_id, client=client)
    location = await GmbLocationRepository(db_session).get_by_id(post.gmb_location_id)
    client.create_local_post_queue[location.google_location_resource] = [GoogleAuthExpiredError("token rejected")]
    client.refresh_should_fail = True

    with pytest.raises(GoogleOAuthGrantInvalidError):
        await pub_service.publish(user_id=owner_id, post_id=post.id)

    assert (await _reload(db_session, post, owner_id)).workflow_status == "PUBLISH_FAILED"
    account = await GmbAccountRepository(db_session).get_locked_by_id(location.gmb_account_id)
    assert account.connected is False


async def test_unpublish_with_dead_grant_is_409_google_auth_failed(db_session):
    owner_id = uuid.uuid4()
    client = FakeGoogleBusinessProfileClient()
    pub_service, published, _ = await _published_post(db_session, owner_id, client=client)
    await _expire_account_token(db_session, published)
    client.refresh_should_fail = True

    with pytest.raises(GoogleOAuthGrantInvalidError) as exc_info:
        await pub_service.google_unpublish(user_id=owner_id, post_id=published.id)

    assert exc_info.value.status_code == 409
    assert exc_info.value.errors[0] == {
        "code": "GOOGLE_AUTH_FAILED",
        "message": exc_info.value.message,
        "reason": "GOOGLE_AUTH_FAILED",
    }
    assert client.delete_local_post_call_log == []
    assert (await _reload(db_session, published, owner_id)).workflow_status == "PUBLISHED"


# ----------------------------------------------------------------------
# Photos
# ----------------------------------------------------------------------
@pytest.mark.parametrize("create_sent", [False, True])
async def test_photo_upload_dead_grant_is_failed_auth_even_after_the_create_marker(create_sent):
    assert classify_upload_failure(_GRANT_INVALID, create_sent=create_sent) == ("FAILED", "GOOGLE_AUTH_FAILED")


@pytest.mark.parametrize("create_sent", [False, True])
@pytest.mark.parametrize("exc", [_TRANSIENT, _CONFIG], ids=["503", "invalid_client"])
async def test_photo_upload_token_failure_is_never_an_unknown_create_outcome(exc, create_sent):
    assert classify_upload_failure(exc, create_sent=create_sent) == ("TRANSIENT", "GOOGLE_UNAVAILABLE")


async def test_photo_upload_ambiguous_create_failure_is_still_unknown():
    """Unchanged: a generic failure after the create marker stays ambiguous."""
    assert classify_upload_failure(ExternalServiceException("timed out"), create_sent=True) == (
        "UNKNOWN",
        "CREATE_OUTCOME_UNKNOWN",
    )


async def test_photo_owner_action_dead_grant_is_409_google_auth_failed():
    reason, message = _google_action_failure(_GRANT_INVALID)
    assert reason == "GOOGLE_AUTH_FAILED"
    error = _google_action_error(_GRANT_INVALID, message, reason)
    assert isinstance(error, GoogleOAuthGrantInvalidError) and error.status_code == 409
    assert error.errors == [{"code": "GOOGLE_AUTH_FAILED", "message": message, "reason": "GOOGLE_AUTH_FAILED"}]


@pytest.mark.parametrize("exc", [_TRANSIENT, _CONFIG], ids=["503", "invalid_client"])
async def test_photo_owner_action_non_grant_token_failure_stays_502_unavailable(exc):
    reason, message = _google_action_failure(exc)
    assert reason == "GOOGLE_UNAVAILABLE"
    error = _google_action_error(exc, message, reason)
    assert not isinstance(error, GoogleOAuthGrantInvalidError) and error.status_code == 502
