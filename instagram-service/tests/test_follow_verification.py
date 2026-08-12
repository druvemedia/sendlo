"""Tests for `MetaFollowVerificationService` — the real Graph-API-backed
follow check. The central property under test: every Meta outcome maps to
exactly one `FollowCheckStatus`, and only `FOLLOWING` is ever reachable
from an actual `is_user_follow_business: true` response — nothing here (an
error, a missing field, a disconnected account) can ever produce
`FOLLOWING` by accident.
"""

import uuid

import pytest

from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.services.follow_verification import MetaFollowVerificationService
from app.services.graph_client import MetaConsentRequiredError, MetaGraphRateLimitedError
from sendlo_shared.enums import FollowCheckStatus
from sendlo_shared.exceptions import ExternalServiceException

from tests.fake_graph_client import FakeInstagramGraphClient

pytestmark = pytest.mark.asyncio


async def _make_account(db_session):
    repo = InstagramAccountRepository(db_session)
    return await repo.upsert_by_instagram_user_id(
        user_id=uuid.uuid4(), instagram_user_id=f"ig-{uuid.uuid4().hex[:8]}", access_token="fake-ig-token"
    )


def _service(db_session, graph_client) -> MetaFollowVerificationService:
    return MetaFollowVerificationService(
        graph_client=graph_client, account_repo=InstagramAccountRepository(db_session)
    )


async def test_true_response_maps_to_following(db_session):
    account = await _make_account(db_session)
    graph_client = FakeInstagramGraphClient()
    graph_client.next_is_user_follow_business = True

    result = await _service(db_session, graph_client).check(
        instagram_account_id=account.id, recipient_id="fan-1"
    )

    assert result.status == FollowCheckStatus.FOLLOWING


async def test_false_response_maps_to_not_following(db_session):
    account = await _make_account(db_session)
    graph_client = FakeInstagramGraphClient()
    graph_client.next_is_user_follow_business = False

    result = await _service(db_session, graph_client).check(
        instagram_account_id=account.id, recipient_id="fan-1"
    )

    assert result.status == FollowCheckStatus.NOT_FOLLOWING


async def test_consent_required_error_maps_to_consent_required_not_not_following(db_session):
    account = await _make_account(db_session)
    graph_client = FakeInstagramGraphClient()
    graph_client.raise_on_get_user_follow_status = MetaConsentRequiredError("consent required")

    result = await _service(db_session, graph_client).check(
        instagram_account_id=account.id, recipient_id="fan-1"
    )

    assert result.status == FollowCheckStatus.CONSENT_REQUIRED


async def test_rate_limited_error_maps_to_rate_limited(db_session):
    account = await _make_account(db_session)
    graph_client = FakeInstagramGraphClient()
    graph_client.raise_on_get_user_follow_status = MetaGraphRateLimitedError("rate limited")

    result = await _service(db_session, graph_client).check(
        instagram_account_id=account.id, recipient_id="fan-1"
    )

    assert result.status == FollowCheckStatus.RATE_LIMITED


async def test_generic_graph_error_maps_to_temporary_error_not_not_following(db_session):
    account = await _make_account(db_session)
    graph_client = FakeInstagramGraphClient()
    graph_client.raise_on_get_user_follow_status = ExternalServiceException("Meta API 500")

    result = await _service(db_session, graph_client).check(
        instagram_account_id=account.id, recipient_id="fan-1"
    )

    assert result.status == FollowCheckStatus.TEMPORARY_ERROR


async def test_missing_field_in_response_maps_to_unknown_not_not_following(db_session):
    account = await _make_account(db_session)

    class _MissingFieldGraphClient(FakeInstagramGraphClient):
        async def get_user_follow_status(self, *, instagram_scoped_id, access_token):
            return {}

    result = await _service(db_session, _MissingFieldGraphClient()).check(
        instagram_account_id=account.id, recipient_id="fan-1"
    )

    assert result.status == FollowCheckStatus.UNKNOWN


async def test_disconnected_or_missing_account_never_returns_following(db_session):
    graph_client = FakeInstagramGraphClient()
    graph_client.next_is_user_follow_business = True  # even if the graph client WOULD say yes

    result = await _service(db_session, graph_client).check(
        instagram_account_id=uuid.uuid4(), recipient_id="fan-1"
    )

    assert result.status == FollowCheckStatus.TEMPORARY_ERROR
    assert graph_client.get_user_follow_status_calls == []  # never even attempted the call


async def test_check_uses_the_connected_accounts_own_access_token(db_session):
    account = await _make_account(db_session)
    graph_client = FakeInstagramGraphClient()

    await _service(db_session, graph_client).check(instagram_account_id=account.id, recipient_id="fan-1")

    assert graph_client.get_user_follow_status_calls == [
        {"instagram_scoped_id": "fan-1", "access_token": account.access_token}
    ]
