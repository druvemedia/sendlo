"""Audit AD-08: account deletion and a Google token refresh for the same account at the same moment.

Real commits on separate connections (the rollback-scoped `db_session` can't show this); Google is faked. Before the
fix a refresh that started before the deletion could store its new token after the credentials had been cleared.
"""

import asyncio
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.models.gmb_account import GmbAccount
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.services.admin_purge_service import AdminPurgeService
from app.services.google_client import GoogleRefreshTokenMissingError
from app.services.oauth_service import GmbOAuthService

pytestmark = pytest.mark.asyncio


class _Google:
    """Each call reports that it was reached, then waits until the test lets it answer."""

    def __init__(self) -> None:
        self.refreshing, self.answer_refresh = asyncio.Event(), asyncio.Event()
        self.revoking, self.answer_revoke = asyncio.Event(), asyncio.Event()
        self.revoked: list[str] = []

    async def refresh_access_token(self, *, refresh_token: str) -> dict:
        self.refreshing.set()
        await self.answer_refresh.wait()
        return {"access_token": "new-access", "refresh_token": "rotated-refresh", "expires_in": 3600}

    async def revoke_token_for_deletion(self, *, token: str) -> str:
        self.revoked.append(token)
        self.revoking.set()
        await self.answer_revoke.wait()
        return "revoked"


@pytest_asyncio.fixture
async def race():
    engine = create_async_engine(get_settings().database_url, pool_size=5)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with factory() as session:
        account = await GmbAccountRepository(session).upsert_by_google_user_id(
            user_id=uuid.uuid4(), google_user_id=f"google-race-{uuid.uuid4().hex[:10]}", access_token="old-access",
            refresh_token="old-refresh", token_expires_at=None, scope="s", email="owner@example.com")
        await session.commit()
    yield factory, account
    async with factory() as session:
        await session.execute(delete(GmbAccount).where(GmbAccount.id == account.id))
        await session.commit()
    await engine.dispose()


async def _refresh(factory, account, google):
    async with factory() as session:
        repo = GmbAccountRepository(session)
        service = GmbOAuthService(settings=get_settings(), oauth_state_repo=None, gmb_account_repo=repo,
                                  google_client=google)
        token = await service.force_refresh_access_token(await repo.get_by_id(account.id))
        await session.commit()
        return token


async def _purge(factory, account, google):
    async with factory() as session:
        result = await AdminPurgeService(session=session, google_client=google).purge_user(account.user_id)
        await session.commit()
        return result


async def _stored(factory, account) -> GmbAccount:
    async with factory() as session:
        return await session.scalar(select(GmbAccount).where(GmbAccount.id == account.id))


def _assert_no_credentials(row: GmbAccount) -> None:
    assert (row.access_token, row.refresh_token, row.token_expires_at, row.connected) == ("", None, None, False)


async def test_a_refresh_answered_after_the_deletion_stores_nothing(race):
    factory, account = race
    google = _Google()
    google.answer_revoke.set()
    refresh = asyncio.create_task(_refresh(factory, account, google))
    await asyncio.wait_for(google.refreshing.wait(), 10)

    result = await asyncio.wait_for(_purge(factory, account, google), 10)
    assert result["credentials_destroyed"] == 1 and google.revoked == ["old-refresh"]

    google.answer_refresh.set()
    with pytest.raises(GoogleRefreshTokenMissingError):  # the caller is told to reconnect; it gets no token
        await asyncio.wait_for(refresh, 10)
    _assert_no_credentials(await _stored(factory, account))


async def test_a_refresh_waiting_while_the_deletion_runs_stores_nothing(race):
    factory, account = race
    google = _Google()
    refresh = asyncio.create_task(_refresh(factory, account, google))
    await asyncio.wait_for(google.refreshing.wait(), 10)
    purge = asyncio.create_task(_purge(factory, account, google))
    await asyncio.wait_for(google.revoking.wait(), 10)

    google.answer_refresh.set()  # Google answers while the deletion holds the row
    await asyncio.sleep(0.3)
    assert not refresh.done(), "the refresh stored its token while the deletion held the account row"
    google.answer_revoke.set()
    purged, refreshed = await asyncio.wait_for(asyncio.gather(purge, refresh, return_exceptions=True), 10)
    assert purged["credentials_destroyed"] == 1 and isinstance(refreshed, GoogleRefreshTokenMissingError)
    _assert_no_credentials(await _stored(factory, account))


async def test_a_refresh_that_finishes_first_has_its_new_token_revoked_and_cleared(race):
    """The deletion waits for the refresh's transaction and then works with the token that is really stored."""
    factory, account = race
    google = _Google()
    google.answer_refresh.set()
    google.answer_revoke.set()
    async with factory() as session:
        repo = GmbAccountRepository(session)
        service = GmbOAuthService(settings=get_settings(), oauth_state_repo=None, gmb_account_repo=repo,
                                  google_client=google)
        assert await service.force_refresh_access_token(await repo.get_by_id(account.id)) == "new-access"
        purge = asyncio.create_task(_purge(factory, account, google))
        await asyncio.sleep(0.3)
        assert not purge.done() and google.revoked == []  # waiting for the refresh to commit
        await session.commit()
    assert (await asyncio.wait_for(purge, 10))["credentials_destroyed"] == 1
    assert google.revoked == ["rotated-refresh"]
    _assert_no_credentials(await _stored(factory, account))
