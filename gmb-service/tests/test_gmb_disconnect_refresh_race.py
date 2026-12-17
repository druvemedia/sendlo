"""Audit XS-03: a disconnect and a Google token refresh for the same account at the same moment, the retry worker,
and account deletion meeting a pending revocation.

Real commits on separate connections (the rollback `db_session` can't show this), Google faked — the same shape as
`test_admin_purge_token_race.py`. Before the fix a refresh that started before the disconnect stored its new token
afterwards, so a disconnected account held a fresh, valid credential.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.db.session import database
from app.models.gmb_account import GmbAccount
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.services.admin_purge_service import AdminPurgeService
from app.services.google_client import GoogleRefreshTokenMissingError
from app.services.oauth_service import GmbOAuthService
from app.workers import review_sync_worker
from sendlo_shared.exceptions import ExternalServiceException

pytestmark = pytest.mark.asyncio


class _Google:
    """Each call reports that it was reached, then waits until the test lets it answer."""

    def __init__(self) -> None:
        self.refreshing, self.answer_refresh = asyncio.Event(), asyncio.Event()
        self.revoking, self.answer_revoke = asyncio.Event(), asyncio.Event()
        self.revoked: list[str] = []
        self.fail_revoke = False

    async def refresh_access_token(self, *, refresh_token: str) -> dict:
        self.refreshing.set()
        await self.answer_refresh.wait()
        return {"access_token": "new-access", "refresh_token": "rotated-refresh", "expires_in": 3600}

    async def revoke_token_for_deletion(self, *, token: str) -> str:
        self.revoked.append(token)
        self.revoking.set()
        await self.answer_revoke.wait()
        if self.fail_revoke:
            raise ExternalServiceException("Google token revocation failed")
        return "revoked"


@pytest_asyncio.fixture
async def race():
    engine = create_async_engine(get_settings().database_url, pool_size=5)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with factory() as session:
        account = await GmbAccountRepository(session).upsert_by_google_user_id(
            user_id=uuid.uuid4(), google_user_id=f"google-xs03-{uuid.uuid4().hex[:10]}", access_token="old-access",
            refresh_token="old-refresh", token_expires_at=datetime.now(timezone.utc) + timedelta(hours=1), scope="s",
            email="owner@example.com")
        await session.commit()
    yield factory, account
    async with factory() as session:
        await session.execute(delete(GmbAccount).where(GmbAccount.id == account.id))
        await session.commit()
    await engine.dispose()


def _oauth(session, google) -> GmbOAuthService:
    return GmbOAuthService(settings=get_settings(), oauth_state_repo=None,
                           gmb_account_repo=GmbAccountRepository(session), google_client=google)


async def _refresh(factory, account, google):
    async with factory() as session:
        repo = GmbAccountRepository(session)
        token = await _oauth(session, google).force_refresh_access_token(await repo.get_by_id(account.id))
        await session.commit()
        return token


async def _disconnect(factory, account, google):
    async with factory() as session:
        await _oauth(session, google).disconnect(user_id=account.user_id, account_id=account.id)


async def _stored(factory, account) -> GmbAccount:
    async with factory() as session:
        return await session.scalar(select(GmbAccount).where(GmbAccount.id == account.id))


def _assert_removed(row: GmbAccount) -> None:
    assert (row.access_token, row.refresh_token, row.token_expires_at, row.connected) == ("", None, None, False)
    assert row.revocation_requested_at is None and row.revocation_next_attempt_at is None


async def test_a_refresh_answered_after_the_disconnect_stores_nothing(race):
    factory, account = race
    google = _Google()
    google.answer_revoke.set()
    refresh = asyncio.create_task(_refresh(factory, account, google))
    await asyncio.wait_for(google.refreshing.wait(), 10)

    await asyncio.wait_for(_disconnect(factory, account, google), 10)
    assert google.revoked == ["old-refresh", "old-access"]

    google.answer_refresh.set()
    with pytest.raises(GoogleRefreshTokenMissingError):  # told to reconnect; nothing stored
        await asyncio.wait_for(refresh, 10)
    _assert_removed(await _stored(factory, account))


async def test_a_refresh_answered_while_google_revokes_waits_and_stores_nothing(race):
    factory, account = race
    google = _Google()
    refresh = asyncio.create_task(_refresh(factory, account, google))
    await asyncio.wait_for(google.refreshing.wait(), 10)
    disconnect = asyncio.create_task(_disconnect(factory, account, google))
    await asyncio.wait_for(google.revoking.wait(), 10)

    google.answer_refresh.set()  # Google answers the refresh while the revocation holds the row
    await asyncio.sleep(0.3)
    assert not refresh.done(), "the refresh went past the row lock held by the revocation"
    google.answer_revoke.set()
    disconnected, refreshed = await asyncio.wait_for(asyncio.gather(disconnect, refresh, return_exceptions=True), 10)
    assert disconnected is None and isinstance(refreshed, GoogleRefreshTokenMissingError)
    _assert_removed(await _stored(factory, account))


async def test_a_refresh_that_finished_first_has_its_new_tokens_revoked(race):
    factory, account = race
    google = _Google()
    google.answer_refresh.set()
    google.answer_revoke.set()
    assert await _refresh(factory, account, google) == "new-access"
    await _disconnect(factory, account, google)
    assert google.revoked == ["rotated-refresh", "new-access"]  # what is really stored, not the old pair
    _assert_removed(await _stored(factory, account))


async def test_a_refresh_during_a_pending_revocation_stores_nothing(race):
    factory, account = race
    google = _Google()
    google.answer_revoke.set()
    google.fail_revoke = True
    await _disconnect(factory, account, google)
    row = await _stored(factory, account)
    assert row.connected is False and row.refresh_token == "old-refresh" and row.revocation_attempts == 1

    google.answer_refresh.set()
    with pytest.raises(GoogleRefreshTokenMissingError):
        await _refresh(factory, account, google)
    row = await _stored(factory, account)
    assert (row.access_token, row.refresh_token) == ("old-access", "old-refresh")  # kept for the retry, unused


async def test_a_refresh_overtaken_by_a_reconnect_keeps_the_new_tokens(race):
    factory, account = race
    google = _Google()
    refresh = asyncio.create_task(_refresh(factory, account, google))
    await asyncio.wait_for(google.refreshing.wait(), 10)
    async with factory() as session:  # the same owner reconnects meanwhile
        await GmbAccountRepository(session).upsert_by_google_user_id(
            user_id=account.user_id, google_user_id=account.google_user_id, access_token="reconnect-access",
            refresh_token="reconnect-refresh", token_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            scope="s", email="owner@example.com")
        await session.commit()
    google.answer_refresh.set()
    assert await asyncio.wait_for(refresh, 10) == "reconnect-access"
    row = await _stored(factory, account)
    assert (row.access_token, row.refresh_token) == ("reconnect-access", "reconnect-refresh")


# ------------------------------------------------------------------------------------------ the retry worker
async def test_the_worker_finishes_a_due_revocation_and_leaves_others_alone(race, monkeypatch):
    factory, account = race
    google = _Google()
    google.answer_revoke.set()
    google.fail_revoke = True
    await _disconnect(factory, account, google)
    google.fail_revoke = False
    monkeypatch.setattr(review_sync_worker, "google_client", google)

    google.revoked.clear()
    await review_sync_worker.finish_disconnects(settings=get_settings())
    assert google.revoked == []  # not due yet: back-off respected
    async with factory() as session:
        await session.execute(update(GmbAccount).where(GmbAccount.id == account.id)
                              .values(revocation_next_attempt_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
        await session.commit()
    try:
        await review_sync_worker.finish_disconnects(settings=get_settings())
    finally:
        await database.dispose()
    assert "old-refresh" in google.revoked
    _assert_removed(await _stored(factory, account))


async def test_a_failing_retry_step_never_stops_review_sync(monkeypatch):
    calls = []

    async def broken(*, settings):
        calls.append(settings)
        raise RuntimeError("database hiccup")

    async def no_due_locations(*args, **kwargs):
        return []

    monkeypatch.setattr(review_sync_worker, "finish_disconnects", broken)
    from app.repositories.gmb_location_repository import GmbLocationRepository

    monkeypatch.setattr(GmbLocationRepository, "get_due_for_review_sync", no_due_locations)
    try:
        await review_sync_worker.run_once(settings=get_settings())
    finally:
        await database.dispose()
    assert len(calls) == 1


# ------------------------------------------------------------------------- account deletion meets a pending one
async def test_account_deletion_with_a_pending_revocation_leaves_nothing_behind(race):
    factory, account = race
    google = _Google()
    google.answer_revoke.set()
    google.fail_revoke = True
    await _disconnect(factory, account, google)  # pending: tokens kept
    google.fail_revoke = False
    async with factory() as session:
        result = await AdminPurgeService(session=session, google_client=google).purge_user(account.user_id)
        await session.commit()
    assert result["credentials_destroyed"] == 1
    async with factory() as session:  # the retry then finds nothing to revoke and clears its marker
        assert await _oauth(session, google).revoke_disconnected(account.id) in ("done", "not_pending")
    row = await _stored(factory, account)
    assert (row.access_token, row.refresh_token, row.connected) == ("", None, False)
    assert row.revocation_next_attempt_at is None
