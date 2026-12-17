"""Task 9B (part A): a reconnect that meets the revocation of an earlier disconnect.

Google may end the whole grant (this user, this app) when Sendlo revokes the old tokens, which can include tokens it
issued to a reconnect a moment earlier. The row lock alone can't prevent that: the reconnect exchanges its code at
Google BEFORE it takes the lock. So:

  * every connect raises `credential_generation`; a revocation and its retries are tied to the generation they were
    created for and do nothing once the row has moved on (reconnected, or disconnected again with newer tokens);
  * a reconnect that may overlap a revocation (one still due, or one that reached Google after the connect flow
    began) confirms its new refresh token with Google before storing it. If Google rejects it the reconnect fails
    (redirect reason `token_exchange_failed`) and nothing is stored; connecting again then works.

Both orderings: the revocation reaches Google first (R1) or the reconnect commits first (R2). Real commits on
separate connections, Google faked — the shape of `test_gmb_disconnect_refresh_race.py`.
"""

from __future__ import annotations

import asyncio
import itertools
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.db.session import database
from app.models.gmb_account import GmbAccount
from app.models.oauth_state import OAuthState
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.google_client import GoogleAuthExpiredError, GoogleOAuthGrantInvalidError, GoogleOAuthTransientError
from app.services.oauth_service import GmbOAuthService
from app.workers import review_sync_worker
from sendlo_shared.exceptions import ExternalServiceException

pytestmark = pytest.mark.asyncio


class _Google:
    """A fake Google that can end the whole grant on revocation, like the real one may.

    `end_grant_on_revoke`: a confirmed revocation also kills every token issued before Google answered it (so also
    the tokens of a reconnect that exchanged its code while the revocation was in flight)."""

    def __init__(self, google_user_id: str) -> None:
        self.google_user_id = google_user_id
        self.end_grant_on_revoke = True
        self.issue_refresh_token = True
        self.refresh_error: Exception | None = None
        self.fail_revoke = False
        self.revoking, self.answer_revoke = asyncio.Event(), asyncio.Event()
        self.answer_revoke.set()
        self.revoked: list[str] = []
        self.refreshed: list[str] = []
        self.issued: list[str] = []
        self.dead: set[str] = set()
        self._n = itertools.count(1)

    def build_authorization_url(self, *, state: str) -> str:
        return f"https://accounts.google.com/o/oauth2/v2/auth?state={state}"

    async def exchange_code_for_tokens(self, *, code: str) -> dict:
        n = next(self._n)
        answer = {"access_token": f"access-{n}", "expires_in": 3600, "scope": "s"}
        self.issued.append(f"access-{n}")
        if self.issue_refresh_token:
            answer["refresh_token"] = f"refresh-{n}"
            self.issued.append(f"refresh-{n}")
        return answer

    async def get_userinfo(self, *, access_token: str) -> dict:
        if access_token in self.dead:
            raise GoogleAuthExpiredError("Google rejected the access token (401)")
        return {"sub": self.google_user_id, "email": "owner@example.com"}

    async def refresh_access_token(self, *, refresh_token: str) -> dict:
        self.refreshed.append(refresh_token)
        if self.refresh_error is not None:
            raise self.refresh_error
        if refresh_token in self.dead:
            raise GoogleOAuthGrantInvalidError(
                "dead", grant_type="refresh_token", http_status=400, oauth_error="invalid_grant")
        return {"access_token": f"confirmed-{refresh_token}", "expires_in": 3600}

    async def revoke_token_for_deletion(self, *, token: str) -> str:
        self.revoked.append(token)
        self.revoking.set()
        await self.answer_revoke.wait()
        if self.fail_revoke:
            raise ExternalServiceException("Google token revocation failed")
        self.dead.add(token)
        if self.end_grant_on_revoke:
            self.dead.update(self.issued)
        return "revoked"


@pytest_asyncio.fixture
async def env():
    engine = create_async_engine(get_settings().database_url, pool_size=8)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    google = _Google(f"google-9b-{uuid.uuid4().hex[:10]}")
    owner = uuid.uuid4()
    account = await _connect(factory, google, owner)
    google.issued.clear()  # the first grant is the one the disconnect revokes; its tokens are "old"
    google.issued.extend([account.access_token, account.refresh_token])
    yield factory, google, account
    async with factory() as session:
        await session.execute(delete(GmbAccount).where(GmbAccount.google_user_id == google.google_user_id))
        await session.execute(delete(OAuthState).where(OAuthState.user_id == owner))
        await session.commit()
    await engine.dispose()


def _oauth(session, google) -> GmbOAuthService:
    return GmbOAuthService(settings=get_settings(), oauth_state_repo=OAuthStateRepository(session),
                           gmb_account_repo=GmbAccountRepository(session), google_client=google)


async def _start(factory, google, user_id) -> str:
    async with factory() as session:
        url = await _oauth(session, google).create_connect_request(user_id=user_id)
        await session.commit()
    return url.split("state=")[1]


async def _callback(factory, google, state) -> GmbAccount:
    async with factory() as session:
        try:
            account = await _oauth(session, google).handle_callback(code="code", state=state)
            await session.commit()
            return account
        except BaseException:
            await session.rollback()
            raise


async def _connect(factory, google, user_id) -> GmbAccount:
    return await _callback(factory, google, await _start(factory, google, user_id))


async def _disconnect(factory, account, google):
    async with factory() as session:
        return await _oauth(session, google).disconnect(user_id=account.user_id, account_id=account.id)


async def _revoke(factory, google, account_id, generation=None) -> str:
    async with factory() as session:
        return await _oauth(session, google).revoke_disconnected(account_id, generation=generation)


async def _row(factory, account_id) -> GmbAccount:
    async with factory() as session:
        return await session.scalar(select(GmbAccount).where(GmbAccount.id == account_id))


def _pending(row: GmbAccount) -> tuple:
    return row.revocation_requested_at, row.revocation_next_attempt_at, row.revocation_generation


# ------------------------------------------------------------------ R1: the revocation is at Google during the reconnect
async def test_r1_a_reconnect_whose_grant_the_revocation_ended_stores_nothing(env):
    factory, google, account = env
    old_refresh = account.refresh_token
    google.answer_revoke.clear()
    disconnect = asyncio.create_task(_disconnect(factory, account, google))
    await asyncio.wait_for(google.revoking.wait(), 10)  # Sendlo is waiting for Google; the row is locked

    state = await _start(factory, google, account.user_id)
    reconnect = asyncio.create_task(_callback(factory, google, state))  # exchanges its code now, then waits
    await asyncio.sleep(0.3)
    assert not reconnect.done(), "the reconnect went past the row lock held by the revocation"
    assert google.issued[-1] == "refresh-2"  # Google issued the new grant while the revocation was in flight

    google.answer_revoke.set()  # Google ends the whole grant, the new tokens with it
    assert await asyncio.wait_for(disconnect, 10) is None  # the disconnect API answer is unchanged
    with pytest.raises(GoogleOAuthGrantInvalidError):  # the callback redirects with token_exchange_failed
        await asyncio.wait_for(reconnect, 10)
    assert google.refreshed == ["refresh-2"]  # confirmed with Google before anything was stored

    row = await _row(factory, account.id)
    assert (row.connected, row.access_token, row.refresh_token) == (False, "", None)
    assert old_refresh in google.revoked and "refresh-2" not in google.revoked

    again = await _connect(factory, google, account.user_id)  # connecting again works
    row = await _row(factory, again.id)
    assert again.id == account.id and row.connected is True
    assert (row.refresh_token, row.access_token) == ("refresh-3", "confirmed-refresh-3")
    assert row.credential_generation == account.credential_generation + 1 and _pending(row) == (None, None, None)


async def test_r1_a_reconnect_whose_grant_survived_is_stored_after_confirmation(env):
    factory, google, account = env
    google.end_grant_on_revoke = False  # Google revoked only the old tokens
    google.answer_revoke.clear()
    disconnect = asyncio.create_task(_disconnect(factory, account, google))
    await asyncio.wait_for(google.revoking.wait(), 10)
    reconnect = asyncio.create_task(_callback(factory, google, await _start(factory, google, account.user_id)))
    await asyncio.sleep(0.3)
    google.answer_revoke.set()
    await asyncio.wait_for(disconnect, 10)
    await asyncio.wait_for(reconnect, 10)

    row = await _row(factory, account.id)
    assert row.connected is True and google.refreshed == ["refresh-2"]
    assert (row.refresh_token, row.access_token) == ("refresh-2", "confirmed-refresh-2")
    assert _pending(row) == (None, None, None) and row.credential_generation == account.credential_generation + 1
    assert await _revoke(factory, google, account.id) == "not_pending"  # nothing left that could revoke it


async def test_r1_a_failed_revocation_still_due_makes_the_reconnect_confirm_its_grant(env):
    factory, google, account = env
    google.fail_revoke = True  # Google's answer is lost: it may or may not have ended the grant
    google.answer_revoke.clear()
    disconnect = asyncio.create_task(_disconnect(factory, account, google))
    await asyncio.wait_for(google.revoking.wait(), 10)
    reconnect = asyncio.create_task(_callback(factory, google, await _start(factory, google, account.user_id)))
    await asyncio.sleep(0.3)
    google.answer_revoke.set()
    await asyncio.wait_for(disconnect, 10)
    await asyncio.wait_for(reconnect, 10)  # the grant is alive (the fake ends it only on a confirmed revocation)

    row = await _row(factory, account.id)
    assert google.refreshed == ["refresh-2"] and row.connected is True and row.refresh_token == "refresh-2"
    assert _pending(row) == (None, None, None)  # the reconnect superseded the pending revocation


# --------------------------------------------------------------------------- R2: the reconnect commits first
async def test_r2_a_retry_listed_before_the_reconnect_does_nothing_after_it(env):
    factory, google, account = env
    google.fail_revoke = True
    await _disconnect(factory, account, google)
    first = await _row(factory, account.id)
    listed = (account.id, first.revocation_generation)  # what a worker pass read just before the reconnect

    google.fail_revoke = False
    await _connect(factory, google, account.user_id)
    revoked = list(google.revoked)
    for _ in range(3):  # repeated retries of the stale job
        assert await _revoke(factory, google, *listed) == "not_pending"
    assert google.revoked == revoked
    row = await _row(factory, account.id)
    assert row.connected is True and row.refresh_token == "refresh-2"


async def test_r2_a_stale_retry_never_acts_for_a_later_disconnect(env):
    factory, google, account = env
    google.fail_revoke = True
    await _disconnect(factory, account, google)  # generation g1 pending
    g1 = (await _row(factory, account.id)).revocation_generation
    reconnected = await _connect(factory, google, account.user_id)
    await _disconnect(factory, reconnected, google)  # disconnected again: generation g2 pending
    g2 = (await _row(factory, account.id)).revocation_generation
    assert g2 == g1 + 1

    revoked = list(google.revoked)
    assert await _revoke(factory, google, account.id, g1) == "not_pending"
    assert google.revoked == revoked  # the g1 job did not touch g2's tokens
    google.fail_revoke = False
    assert await _revoke(factory, google, account.id, g2) == "done"
    assert google.revoked[len(revoked):] == ["refresh-2", "confirmed-refresh-2"]  # exactly g2's own (confirmed) tokens
    row = await _row(factory, account.id)
    assert (row.connected, row.refresh_token, row.access_token) == (False, None, "")


async def test_r2_the_worker_passes_the_generation_it_listed(env, monkeypatch):
    factory, google, account = env
    google.fail_revoke = True
    await _disconnect(factory, account, google)
    stale = [(account.id, (await _row(factory, account.id)).revocation_generation)]
    reconnected = await _connect(factory, google, account.user_id)
    await _disconnect(factory, reconnected, google)  # a newer revocation is pending now, for refresh-2
    google.fail_revoke = False
    google.revoked.clear()

    async def listed_before_the_reconnect(self, *, limit):
        return stale

    monkeypatch.setattr(GmbAccountRepository, "list_revocations_due", listed_before_the_reconnect)
    monkeypatch.setattr(review_sync_worker, "google_client", google)
    try:
        assert await review_sync_worker.finish_disconnects(settings=get_settings()) == 0
    finally:
        await database.dispose()
    assert google.revoked == []  # the stale job did not revoke the newer generation's tokens
    row = await _row(factory, account.id)
    assert row.refresh_token == "refresh-2" and row.revocation_generation == stale[0][1] + 1


async def test_the_worker_lists_the_generation_of_each_due_revocation(env):
    factory, google, account = env
    google.fail_revoke = True
    await _disconnect(factory, account, google)
    async with factory() as session:
        await session.execute(update(GmbAccount).where(GmbAccount.id == account.id)
                              .values(revocation_next_attempt_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
        await session.commit()
        due = await GmbAccountRepository(session).list_revocations_due(limit=1000)
    assert (account.id, account.credential_generation) in due


async def test_repeated_retries_of_the_current_generation_keep_working_until_confirmed(env):
    factory, google, account = env
    google.fail_revoke = True
    await _disconnect(factory, account, google)
    generation = (await _row(factory, account.id)).revocation_generation
    for attempts in (2, 3, 4):
        assert await _revoke(factory, google, account.id, generation) == "retry"
        assert (await _row(factory, account.id)).revocation_attempts == attempts
    google.fail_revoke = False
    assert await _revoke(factory, google, account.id, generation) == "done"
    assert await _revoke(factory, google, account.id, generation) == "not_pending"


async def test_a_marker_left_for_replaced_credentials_is_dropped_not_acted_on(env):
    factory, google, account = env
    async with factory() as session:  # an inconsistent row: pending for an older generation than it holds
        await session.execute(update(GmbAccount).where(GmbAccount.id == account.id).values(
            connected=False, revocation_requested_at=datetime.now(timezone.utc),
            revocation_next_attempt_at=datetime.now(timezone.utc), revocation_generation=account.credential_generation - 1))
        await session.commit()
    assert await _revoke(factory, google, account.id) == "not_pending"
    row = await _row(factory, account.id)
    assert google.revoked == [] and row.refresh_token == account.refresh_token and _pending(row) == (None, None, None)


# ------------------------------------------------------------------------------- the confirmation step itself
async def test_without_a_refresh_token_a_dead_access_token_is_refused(env):
    factory, google, account = env
    google.issue_refresh_token = False  # Google issued only an access token
    google.answer_revoke.clear()
    disconnect = asyncio.create_task(_disconnect(factory, account, google))
    await asyncio.wait_for(google.revoking.wait(), 10)
    reconnect = asyncio.create_task(_callback(factory, google, await _start(factory, google, account.user_id)))
    await asyncio.sleep(0.3)  # its first userinfo call succeeded: the grant was still alive then
    google.answer_revoke.set()
    await asyncio.wait_for(disconnect, 10)
    with pytest.raises(GoogleAuthExpiredError):  # checked again after the revocation: dead, nothing stored
        await asyncio.wait_for(reconnect, 10)
    row = await _row(factory, account.id)
    assert (row.connected, row.access_token, row.refresh_token) == (False, "", None) and google.refreshed == []


async def test_without_a_refresh_token_a_live_access_token_is_stored_as_before(env):
    factory, google, account = env
    google.fail_revoke = True
    await _disconnect(factory, account, google)  # pending; nothing ended at Google
    google.issue_refresh_token = False
    again = await _connect(factory, google, account.user_id)
    row = await _row(factory, again.id)
    # the existing rule for a disconnected account: the old refresh token is dropped, the new access token kept
    assert row.connected is True and (row.access_token, row.refresh_token) == ("access-2", None)
    assert _pending(row) == (None, None, None) and google.refreshed == []


async def test_google_unreachable_during_the_confirmation_refuses_the_reconnect(env):
    factory, google, account = env
    google.fail_revoke = True
    await _disconnect(factory, account, google)
    google.refresh_error = GoogleOAuthTransientError("timeout", grant_type="refresh_token", oauth_error="timeout")
    with pytest.raises(GoogleOAuthTransientError):
        await _connect(factory, google, account.user_id)
    row = await _row(factory, account.id)
    assert row.connected is False and row.refresh_token == account.refresh_token
    assert row.revocation_generation == account.credential_generation  # the pending revocation is untouched


async def test_a_reconnect_long_after_a_finished_revocation_is_not_checked(env):
    factory, google, account = env
    await _disconnect(factory, account, google)  # confirmed and removed
    async with factory() as session:
        await session.execute(update(GmbAccount).where(GmbAccount.id == account.id)
                              .values(revocation_last_call_at=datetime.now(timezone.utc) - timedelta(hours=1)))
        await session.commit()
    again = await _connect(factory, google, account.user_id)
    assert google.refreshed == []
    row = await _row(factory, again.id)
    assert row.connected is True and (row.refresh_token, row.access_token) == ("refresh-2", "access-2")


async def test_a_first_connect_and_a_plain_reconnect_are_not_checked(env):
    factory, google, account = env
    again = await _connect(factory, google, account.user_id)  # still connected, nothing revoked
    assert google.refreshed == []
    assert (await _row(factory, again.id)).credential_generation == account.credential_generation + 1
