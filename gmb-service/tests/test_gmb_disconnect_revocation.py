"""Audit XS-03: disconnecting a Google account revokes BOTH tokens and removes them only once Google confirmed.

Before the fix the disconnect revoked the access token only, best effort, and kept both tokens stored: the refresh
token (the lasting credential) stayed valid at Google and in Sendlo's database. Now:

  * the disconnect is committed first (`connected=false` plus a pending-revocation marker), so it holds whatever Google
    answers and no refresh can store a token afterwards;
  * the refresh token and then the access token are revoked; both are removed only when each is confirmed revoked or
    already invalid; otherwise they stay (unused) and the review-sync worker retries with growing back-off;
  * a reconnect cancels a pending retry, so it can never revoke the new grant.

Rollback `db_session`, fake Google. The races with a concurrent refresh need real commits:
`test_gmb_disconnect_refresh_race.py`.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models.gmb_account import GmbAccount
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.google_client import GoogleRefreshTokenMissingError
from app.services.oauth_service import GmbOAuthService
from sendlo_shared.exceptions import NotFoundException
from tests.fake_google_client import FakeGoogleBusinessProfileClient

pytestmark = pytest.mark.asyncio


def _service(db, google) -> GmbOAuthService:
    return GmbOAuthService(settings=get_settings(), oauth_state_repo=OAuthStateRepository(db),
                           gmb_account_repo=GmbAccountRepository(db), google_client=google)


async def _connected(db, google, user_id=None) -> tuple[GmbOAuthService, GmbAccount]:
    service = _service(db, google)
    user_id = user_id or uuid.uuid4()
    state = (await service.create_connect_request(user_id=user_id)).split("state=")[1]
    account = await service.handle_callback(code="auth-code", state=state)
    await db.commit()
    return service, account


async def _row(db, account_id) -> GmbAccount:
    return await db.scalar(select(GmbAccount).where(GmbAccount.id == account_id).execution_options(populate_existing=True))


def _no_credentials(row: GmbAccount) -> bool:
    return (row.access_token, row.refresh_token, row.token_expires_at) == ("", None, None)


def _no_pending(row: GmbAccount) -> bool:
    return (row.revocation_requested_at, row.revocation_next_attempt_at, row.revocation_attempts) == (None, None, 0)


async def test_both_tokens_are_revoked_then_removed(db_session):
    google = FakeGoogleBusinessProfileClient()
    service, account = await _connected(db_session, google)
    access = account.access_token

    assert await service.disconnect(user_id=account.user_id, account_id=account.id) is None
    assert google.revoked_tokens == ["fake-refresh-token", access]  # the lasting credential first
    row = await _row(db_session, account.id)
    assert row.connected is False and _no_credentials(row) and _no_pending(row)
    assert row.email == "owner@example.com" and row.google_user_id  # the account record itself stays


async def test_a_partial_failure_keeps_both_tokens_and_retries_with_backoff(db_session):
    google = FakeGoogleBusinessProfileClient()
    service, account = await _connected(db_session, google)
    google.unrevokable_tokens = {"fake-refresh-token"}
    before = datetime.now(timezone.utc)

    await service.disconnect(user_id=account.user_id, account_id=account.id)  # still succeeds for the owner
    assert google.revoked_tokens == ["fake-refresh-token", account.access_token]  # the second is still tried
    row = await _row(db_session, account.id)
    assert row.connected is False
    assert row.refresh_token == "fake-refresh-token" and row.access_token  # not removed: Google didn't confirm
    assert row.revocation_requested_at is not None and row.revocation_attempts == 1
    assert row.revocation_next_attempt_at >= before + timedelta(seconds=59)

    for attempts, delay in ((2, 2), (3, 4), (4, 8)):  # doubling back-off
        now = datetime.now(timezone.utc)
        assert await service.revoke_disconnected(account.id) == "retry"
        row = await _row(db_session, account.id)
        assert row.revocation_attempts == attempts
        assert now + timedelta(minutes=delay) - timedelta(seconds=5) <= row.revocation_next_attempt_at
        assert row.revocation_next_attempt_at <= datetime.now(timezone.utc) + timedelta(minutes=delay)

    google.unrevokable_tokens = set()  # Google is reachable again
    assert await service.revoke_disconnected(account.id) == "done"
    row = await _row(db_session, account.id)
    assert _no_credentials(row) and _no_pending(row) and row.connected is False
    assert await service.revoke_disconnected(account.id) == "not_pending"  # once only


async def test_the_backoff_is_capped(db_session):
    google = FakeGoogleBusinessProfileClient()
    service, account = await _connected(db_session, google)
    google.unrevokable_tokens = {"fake-refresh-token"}
    await service.disconnect(user_id=account.user_id, account_id=account.id)
    row = await _row(db_session, account.id)
    row.revocation_attempts = 40
    await db_session.commit()
    assert await service.revoke_disconnected(account.id) == "retry"
    row = await _row(db_session, account.id)
    assert row.revocation_next_attempt_at <= datetime.now(timezone.utc) + timedelta(hours=6)


async def test_an_expired_access_token_is_not_sent_to_google(db_session):
    google = FakeGoogleBusinessProfileClient()
    service, account = await _connected(db_session, google)
    row = await _row(db_session, account.id)
    row.token_expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    await db_session.commit()
    await service.disconnect(user_id=account.user_id, account_id=account.id)
    assert google.revoked_tokens == ["fake-refresh-token"]
    assert _no_credentials(await _row(db_session, account.id))


async def test_tokens_google_already_considers_invalid_count_as_revoked(db_session):
    google = FakeGoogleBusinessProfileClient()
    service, account = await _connected(db_session, google)
    google.revoked_tokens = ["fake-refresh-token", account.access_token]  # e.g. the owner removed access at Google
    await service.disconnect(user_id=account.user_id, account_id=account.id)
    assert _no_credentials(await _row(db_session, account.id))


async def test_no_refresh_stores_a_token_while_the_revocation_is_pending(db_session):
    google = FakeGoogleBusinessProfileClient()
    service, account = await _connected(db_session, google)
    google.unrevokable_tokens = {"fake-refresh-token"}
    await service.disconnect(user_id=account.user_id, account_id=account.id)

    account_id, access = account.id, account.access_token
    # A worker that loaded the account before the disconnect refreshes it now: Google answers with a new token...
    with pytest.raises(GoogleRefreshTokenMissingError):
        await service.force_refresh_access_token(await _row(db_session, account_id))
    assert google.refresh_calls == 1
    await db_session.rollback()
    row = await _row(db_session, account_id)  # ...which is never stored
    assert row.connected is False and (row.access_token, row.refresh_token) == (access, "fake-refresh-token")


async def test_after_removal_the_account_asks_for_a_reconnect(db_session):
    google = FakeGoogleBusinessProfileClient()
    service, account = await _connected(db_session, google)
    await service.disconnect(user_id=account.user_id, account_id=account.id)
    row = await _row(db_session, account.id)
    with pytest.raises(GoogleRefreshTokenMissingError):  # 409 "reconnect", never a blank bearer token sent to Google
        await service.get_valid_access_token(row)
    assert google.refresh_calls == 0


async def test_a_reconnect_cancels_a_pending_revocation(db_session):
    google = FakeGoogleBusinessProfileClient()
    service, account = await _connected(db_session, google)
    google.unrevokable_tokens = {"fake-refresh-token"}
    await service.disconnect(user_id=account.user_id, account_id=account.id)
    google.refresh_token = "new-refresh-token"

    await _connected(db_session, google, user_id=account.user_id)
    row = await _row(db_session, account.id)
    assert row.connected is True and row.refresh_token == "new-refresh-token" and _no_pending(row)
    revoked = list(google.revoked_tokens)
    assert await service.revoke_disconnected(account.id) == "not_pending"
    assert google.revoked_tokens == revoked  # the new grant is never revoked by the old disconnect
    assert (await _row(db_session, account.id)).refresh_token == "new-refresh-token"


async def test_only_the_owner_can_disconnect(db_session):
    google = FakeGoogleBusinessProfileClient()
    service, account = await _connected(db_session, google)
    with pytest.raises(NotFoundException):
        await service.disconnect(user_id=uuid.uuid4(), account_id=account.id)
    row = await _row(db_session, account.id)
    assert row.connected is True and _no_pending(row) and google.revoked_tokens == []
