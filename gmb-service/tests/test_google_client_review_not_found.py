"""Typed review-resource 404s: `get_review` / `update_review_reply` raise
operation-specific subclasses of `GoogleResourceNotFoundError`; every OTHER
Google resource keeps the plain base type. Mocked HTTP (`respx`) — same
posture as `test_google_client_reply_publishing.py`.
"""

import httpx
import pytest
import respx

from app.core.config import Settings
from app.services.google_client import (
    GoogleAuthExpiredError,
    GoogleBusinessProfileClient,
    GooglePermissionDeniedError,
    GoogleRateLimitedError,
    GoogleResourceNotFoundError,
    GoogleReviewNotFoundError,
    GoogleReviewReadNotFoundError,
    GoogleReviewReplyNotFoundError,
)
from sendlo_shared.exceptions import ExternalServiceException

pytestmark = pytest.mark.asyncio

_BASE = "https://mybusiness.googleapis.com/v4"
_LOCATION_RESOURCE = "accounts/12345/locations/67890"
_REVIEW_RESOURCE = f"{_LOCATION_RESOURCE}/reviews/rev-1"
_NOT_FOUND = {"error": {"code": 404, "message": "Requested entity was not found."}}


def _client() -> GoogleBusinessProfileClient:
    return GoogleBusinessProfileClient(Settings(GMB_REVIEWS_BASE_URL=_BASE))


@respx.mock
async def test_review_get_404_raises_the_review_read_type():
    respx.get(f"{_BASE}/{_REVIEW_RESOURCE}").mock(return_value=httpx.Response(404, json=_NOT_FOUND))
    client = _client()

    with pytest.raises(GoogleReviewReadNotFoundError) as exc_info:
        await client.get_review(access_token="secret-token", review_resource=_REVIEW_RESOURCE)

    assert exc_info.value.operation == "GET_REVIEW"
    # Backward compatible: still a GoogleResourceNotFoundError / ExternalServiceException.
    assert isinstance(exc_info.value, GoogleReviewNotFoundError)
    assert isinstance(exc_info.value, GoogleResourceNotFoundError)
    assert isinstance(exc_info.value, ExternalServiceException)
    await client.close()


@respx.mock
async def test_update_reply_404_raises_the_review_reply_type():
    respx.put(f"{_BASE}/{_REVIEW_RESOURCE}/reply").mock(return_value=httpx.Response(404, json=_NOT_FOUND))
    client = _client()

    with pytest.raises(GoogleReviewReplyNotFoundError) as exc_info:
        await client.update_review_reply(access_token="secret-token", review_resource=_REVIEW_RESOURCE, comment="Thanks!")

    assert exc_info.value.operation == "UPDATE_REPLY"
    assert not isinstance(exc_info.value, GoogleReviewReadNotFoundError)
    assert isinstance(exc_info.value, GoogleResourceNotFoundError)
    await client.close()


@respx.mock
async def test_review_404_message_exposes_neither_credentials_nor_resource_url():
    respx.get(f"{_BASE}/{_REVIEW_RESOURCE}").mock(return_value=httpx.Response(404, json=_NOT_FOUND))
    respx.put(f"{_BASE}/{_REVIEW_RESOURCE}/reply").mock(return_value=httpx.Response(404, json=_NOT_FOUND))
    client = _client()

    with pytest.raises(GoogleReviewNotFoundError) as get_exc:
        await client.get_review(access_token="secret-token", review_resource=_REVIEW_RESOURCE)
    with pytest.raises(GoogleReviewNotFoundError) as put_exc:
        await client.update_review_reply(access_token="secret-token", review_resource=_REVIEW_RESOURCE, comment="Hello there")

    for exc in (get_exc.value, put_exc.value):
        message = str(exc)
        assert "secret-token" not in message
        assert "Hello there" not in message
        assert "http" not in message and "accounts/12345" not in message
        assert "Requested entity was not found" in message
    await client.close()


@respx.mock
async def test_location_profile_get_404_stays_the_plain_base_type():
    settings = Settings(GMB_REVIEWS_BASE_URL=_BASE)
    respx.get(url__startswith=settings.gmb_business_information_base_url).mock(
        return_value=httpx.Response(404, json=_NOT_FOUND)
    )
    client = GoogleBusinessProfileClient(settings)

    with pytest.raises(GoogleResourceNotFoundError) as exc_info:
        await client.get_location(access_token="t", location_resource="locations/67890")

    assert type(exc_info.value) is GoogleResourceNotFoundError
    await client.close()


@respx.mock
async def test_account_locations_list_404_stays_the_plain_base_type():
    settings = Settings(GMB_REVIEWS_BASE_URL=_BASE)
    respx.get(url__startswith=settings.gmb_business_information_base_url).mock(
        return_value=httpx.Response(404, json=_NOT_FOUND)
    )
    client = GoogleBusinessProfileClient(settings)

    with pytest.raises(GoogleResourceNotFoundError) as exc_info:
        await client.list_locations(access_token="t", account_resource="accounts/12345")

    assert type(exc_info.value) is GoogleResourceNotFoundError
    await client.close()


@respx.mock
async def test_local_post_404s_stay_the_plain_base_type():
    respx.post(f"{_BASE}/{_LOCATION_RESOURCE}/localPosts").mock(return_value=httpx.Response(404, json=_NOT_FOUND))
    respx.get(f"{_BASE}/{_LOCATION_RESOURCE}/localPosts/p1").mock(return_value=httpx.Response(404, json=_NOT_FOUND))
    client = _client()

    with pytest.raises(GoogleResourceNotFoundError) as create_exc:
        await client.create_local_post(access_token="t", location_resource=_LOCATION_RESOURCE, post={"summary": "x"})
    with pytest.raises(GoogleResourceNotFoundError) as get_exc:
        await client.get_local_post(access_token="t", post_resource=f"{_LOCATION_RESOURCE}/localPosts/p1")

    assert type(create_exc.value) is GoogleResourceNotFoundError
    assert type(get_exc.value) is GoogleResourceNotFoundError
    await client.close()


@respx.mock
async def test_reviews_list_404_stays_the_plain_base_type():
    respx.get(f"{_BASE}/{_LOCATION_RESOURCE}/reviews").mock(return_value=httpx.Response(404, json=_NOT_FOUND))
    client = _client()

    with pytest.raises(GoogleResourceNotFoundError) as exc_info:
        await client.list_reviews_page(access_token="t", location_resource=_LOCATION_RESOURCE)

    assert type(exc_info.value) is GoogleResourceNotFoundError
    await client.close()


@respx.mock
@pytest.mark.parametrize(
    ("status", "expected"),
    [(401, GoogleAuthExpiredError), (403, GooglePermissionDeniedError), (429, GoogleRateLimitedError)],
)
async def test_other_review_statuses_keep_their_existing_types(status, expected):
    respx.get(f"{_BASE}/{_REVIEW_RESOURCE}").mock(
        return_value=httpx.Response(status, json={"error": {"code": status, "message": "x"}})
    )
    respx.put(f"{_BASE}/{_REVIEW_RESOURCE}/reply").mock(
        return_value=httpx.Response(status, json={"error": {"code": status, "message": "x"}})
    )
    client = _client()

    with pytest.raises(expected):
        await client.get_review(access_token="t", review_resource=_REVIEW_RESOURCE)
    with pytest.raises(expected):
        await client.update_review_reply(access_token="t", review_resource=_REVIEW_RESOURCE, comment="c")
    await client.close()


@respx.mock
async def test_review_5xx_stays_a_generic_external_service_error():
    respx.get(f"{_BASE}/{_REVIEW_RESOURCE}").mock(return_value=httpx.Response(503, json={"error": {"code": 503}}))
    client = _client()

    with pytest.raises(ExternalServiceException) as exc_info:
        await client.get_review(access_token="t", review_resource=_REVIEW_RESOURCE)

    assert not isinstance(exc_info.value, GoogleResourceNotFoundError)
    await client.close()


@respx.mock
async def test_account_list_404_stays_the_plain_base_type():
    settings = Settings(GMB_REVIEWS_BASE_URL=_BASE)
    respx.get(url__startswith=settings.gmb_account_management_base_url).mock(
        return_value=httpx.Response(404, json=_NOT_FOUND)
    )
    client = GoogleBusinessProfileClient(settings)

    with pytest.raises(GoogleResourceNotFoundError) as exc_info:
        await client.list_business_accounts(access_token="t")

    assert type(exc_info.value) is GoogleResourceNotFoundError
    await client.close()


@respx.mock
async def test_categories_404_stays_the_plain_base_type():
    settings = Settings(GMB_REVIEWS_BASE_URL=_BASE)
    respx.get(url__startswith=settings.gmb_business_information_base_url).mock(
        return_value=httpx.Response(404, json=_NOT_FOUND)
    )
    client = GoogleBusinessProfileClient(settings)

    with pytest.raises(GoogleResourceNotFoundError) as exc_info:
        await client.get_categories(access_token="t", category_names=["categories/gcid:x"])

    assert type(exc_info.value) is GoogleResourceNotFoundError
    await client.close()


@respx.mock
async def test_the_review_typed_classes_are_never_raised_for_a_non_review_operation():
    """Belt and braces over the per-resource tests above: every non-review 404 the
    client can produce is exactly the base class, i.e. none is a review subclass."""
    settings = Settings(GMB_REVIEWS_BASE_URL=_BASE)
    respx.route().mock(return_value=httpx.Response(404, json=_NOT_FOUND))
    client = GoogleBusinessProfileClient(settings)
    calls = [
        client.list_business_accounts(access_token="t"),
        client.list_locations(access_token="t", account_resource="accounts/1"),
        client.get_location(access_token="t", location_resource="locations/2"),
        client.get_categories(access_token="t", category_names=["categories/gcid:x"]),
        client.list_reviews_page(access_token="t", location_resource=_LOCATION_RESOURCE),
        client.create_local_post(access_token="t", location_resource=_LOCATION_RESOURCE, post={"summary": "x"}),
        client.get_local_post(access_token="t", post_resource=f"{_LOCATION_RESOURCE}/localPosts/p"),
    ]
    for call in calls:
        with pytest.raises(GoogleResourceNotFoundError) as exc_info:
            await call
        assert not isinstance(exc_info.value, GoogleReviewNotFoundError)
    await client.close()


@respx.mock
async def test_a_review_404_is_logged_without_the_review_resource_url_or_token(caplog):
    import logging

    caplog.set_level(logging.INFO)
    respx.get(f"{_BASE}/{_REVIEW_RESOURCE}").mock(return_value=httpx.Response(404, json=_NOT_FOUND))
    respx.put(f"{_BASE}/{_REVIEW_RESOURCE}/reply").mock(return_value=httpx.Response(404, json=_NOT_FOUND))
    client = _client()

    with pytest.raises(GoogleReviewNotFoundError):
        await client.get_review(access_token="secret-token", review_resource=_REVIEW_RESOURCE)
    with pytest.raises(GoogleReviewNotFoundError):
        await client.update_review_reply(access_token="secret-token", review_resource=_REVIEW_RESOURCE, comment="Private reply text")

    # This client's own records only. (The httpx library separately logs its own
    # `HTTP Request: ...` INFO line for EVERY call, for every resource — global,
    # pre-existing behaviour that this change deliberately does not touch.)
    dump = " ".join(str(r.__dict__) for r in caplog.records if r.name == "gmb-service.google_client")
    assert "google_api.error" in dump  # still logged, so operators still see the 404
    for forbidden in ("accounts/12345", "rev-1", "secret-token", "Private reply text", "mybusiness.googleapis.com"):
        assert forbidden not in dump
    await client.close()


@respx.mock
async def test_non_review_404s_keep_their_existing_log_shape(caplog):
    """Every other resource keeps its log line and path shape; since log-privacy the Google ids in the path
    are masked (`localPosts/<id>`), never logged verbatim."""
    import logging

    caplog.set_level(logging.INFO)
    respx.get(f"{_BASE}/{_LOCATION_RESOURCE}/localPosts/p1").mock(return_value=httpx.Response(404, json=_NOT_FOUND))
    client = _client()

    with pytest.raises(GoogleResourceNotFoundError):
        await client.get_local_post(access_token="t", post_resource=f"{_LOCATION_RESOURCE}/localPosts/p1")

    # The client's own error record (httpx's request line is suppressed by configure_gmb_logging in production;
    # see test_gmb_log_privacy.py).
    logged = " ".join(str(r.__dict__) for r in caplog.records if r.getMessage() == "google_api.error")
    assert "localPosts/<id>" in logged and "localPosts/p1" not in logged
    await client.close()
