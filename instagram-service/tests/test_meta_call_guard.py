"""Tests for `MetaCallGuard` — the account/rate-limit check shared by
`DeliveryManager.send_dm_now` and `PublicReplyExecutor`.
"""

import uuid

import pytest

from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.services.exceptions import AccountUnavailable, MetaRateLimited
from app.services.meta_call_guard import MetaCallGuard

pytestmark = pytest.mark.asyncio


class _StubRateLimiter:
    def __init__(self, *, limited: bool = False) -> None:
        self.limited = limited

    async def is_rate_limited(self, *, instagram_account_id, user_id) -> bool:
        return self.limited


async def _make_account(db_session, *, connected: bool = True):
    repo = InstagramAccountRepository(db_session)
    account = await repo.upsert_by_instagram_user_id(
        user_id=uuid.uuid4(), instagram_user_id=f"ig-{uuid.uuid4().hex[:8]}", access_token="fake-ig-token"
    )
    if not connected:
        await repo.disconnect(account)
    return account


async def test_returns_the_account_when_connected_and_not_rate_limited(db_session):
    account = await _make_account(db_session)
    guard = MetaCallGuard(
        account_repo=InstagramAccountRepository(db_session), rate_limiter=_StubRateLimiter(limited=False)
    )

    result = await guard.ensure_can_call(instagram_account_id=account.id, user_id=account.user_id)

    assert result.id == account.id


async def test_raises_account_unavailable_when_missing(db_session):
    guard = MetaCallGuard(
        account_repo=InstagramAccountRepository(db_session), rate_limiter=_StubRateLimiter(limited=False)
    )

    with pytest.raises(AccountUnavailable):
        await guard.ensure_can_call(instagram_account_id=uuid.uuid4(), user_id=uuid.uuid4())


async def test_raises_account_unavailable_when_disconnected(db_session):
    account = await _make_account(db_session, connected=False)
    guard = MetaCallGuard(
        account_repo=InstagramAccountRepository(db_session), rate_limiter=_StubRateLimiter(limited=False)
    )

    with pytest.raises(AccountUnavailable):
        await guard.ensure_can_call(instagram_account_id=account.id, user_id=account.user_id)


async def test_raises_meta_rate_limited_when_limited(db_session):
    account = await _make_account(db_session)
    guard = MetaCallGuard(
        account_repo=InstagramAccountRepository(db_session), rate_limiter=_StubRateLimiter(limited=True)
    )

    with pytest.raises(MetaRateLimited):
        await guard.ensure_can_call(instagram_account_id=account.id, user_id=account.user_id)
