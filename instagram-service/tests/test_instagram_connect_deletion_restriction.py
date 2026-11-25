"""H1 / H-A (2026-11-24): a restricted account — locked by a manual admin hard
delete, deleted and kept in the snapshot by auth-service's tombstone, or with an
open self-service deletion request — can neither START (`POST /oauth/connect`)
nor COMPLETE (`GET /oauth/callback`) an Instagram connection, nor refresh one
(`POST /accounts/{id}/refresh-profile`, `POST /accounts/{id}/media/sync`).

Before this, a still-valid access token issued before the lock could connect a
new Instagram account after the hard delete's instagram step had already run;
the row, its long-lived token and its webhook subscription then outlived the
deleted identity.

The gate is the REAL `AccountRestrictionGate`, enabled, with
`refresh_after_seconds=0` (every check re-reads the snapshot, so a test can
restrict a user between connect and callback) and an in-memory snapshot
fetcher in auth-service's role. "locked" and "tombstoned" are the two ways an id
reaches that snapshot (auth-service tests prove the tombstone part:
`test_identity_deletion_keeps_the_id_restricted_through_a_tombstone`); both must
be refused identically. Meta is a recording fake — every call is counted.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

import app.core.account_restriction as account_restriction
from app.api.deps import get_media_sync_service, get_oauth_service
from app.core.config import get_settings
from app.db.session import database, get_db
from app.main import app
from app.models.account_restriction_snapshot import account_restriction_snapshot
from app.models.instagram_account import InstagramAccount
from app.models.oauth_state import OAuthState
from app.repositories.creator_media_repository import CreatorMediaRepository
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.media_sync_service import MediaSyncService
from app.services.oauth_service import InstagramOAuthService
from sendlo_shared.account_restrictions import (
    AccountRestrictedException,
    AccountRestrictionGate,
    RestrictionUnavailableException,
)
from sendlo_shared.exceptions import UnauthorizedException
from sendlo_shared.security import create_access_token
from tests.fake_graph_client import FakeInstagramGraphClient

HOW_RESTRICTED = ["locked-by-hard-delete", "deleted-tombstoned", "self-service-request-open"]


class RecordingGraph(FakeInstagramGraphClient):
    """Counts every Meta call that matters here."""

    def __init__(self, **kwargs) -> None:
        super().__init__(instagram_user_id=f"ig-{uuid.uuid4().hex[:10]}", **kwargs)
        self.meta_calls: list[str] = []

    async def exchange_code_for_short_lived_token(self, *, code: str):
        self.meta_calls.append("exchange_code")
        return await super().exchange_code_for_short_lived_token(code=code)

    async def exchange_for_long_lived_token(self, *, short_lived_token: str):
        self.meta_calls.append("long_lived_token")
        return await super().exchange_for_long_lived_token(short_lived_token=short_lived_token)

    async def get_instagram_account_details(self, *, access_token: str) -> dict:
        self.meta_calls.append("account_details")
        return await super().get_instagram_account_details(access_token=access_token)

    async def subscribe_account_webhooks(self, *, access_token: str) -> bool:
        self.meta_calls.append("subscribe_webhooks")
        return await super().subscribe_account_webhooks(access_token=access_token)

    async def unsubscribe_account_webhooks(self, *, access_token: str) -> bool:
        self.meta_calls.append("unsubscribe_webhooks")
        return await super().unsubscribe_account_webhooks(access_token=access_token)


class Snapshot:
    """auth-service's role: the restricted set (None = auth-service unreachable -> UNKNOWN)."""

    def __init__(self) -> None:
        self.restricted: set[str] | None = set()

    async def fetch(self) -> dict:
        if self.restricted is None:
            raise ConnectionError("auth-service unreachable")
        return {"user_ids": sorted(self.restricted), "server_time": datetime.now(timezone.utc).isoformat()}


@asynccontextmanager
async def _no_table():
    raise RuntimeError("snapshot table deliberately unavailable in this test")
    yield  # pragma: no cover


def _gate(snapshot: Snapshot) -> AccountRestrictionGate:
    return AccountRestrictionGate(table=account_restriction_snapshot, session_factory=_no_table,
                                  fetch_snapshot=snapshot.fetch, enabled=True,
                                  refresh_after_seconds=0.0, max_staleness_seconds=0.0)


@pytest.fixture
def snapshot(monkeypatch) -> Snapshot:
    snap = Snapshot()
    monkeypatch.setattr(account_restriction, "restriction_gate", _gate(snap))
    return snap


def _service(db_session, graph: RecordingGraph) -> InstagramOAuthService:
    return InstagramOAuthService(settings=get_settings(), oauth_state_repo=OAuthStateRepository(db_session),
                                 instagram_account_repo=InstagramAccountRepository(db_session), graph_client=graph,
                                 event_publisher=None)


async def _rows(db_session, model, user_id):
    return list(await db_session.scalars(select(model).where(model.user_id == user_id)))


def _state_from(url: str) -> str:
    return url.split("state=")[1].split("&")[0]


# ------------------------------------------------------------------------------------------- service level
@pytest.mark.asyncio
@pytest.mark.parametrize("how", HOW_RESTRICTED)
async def test_a_restricted_user_cannot_start_a_connection_and_no_state_is_minted(db_session, snapshot, how):
    user_id = uuid.uuid4()
    snapshot.restricted = {str(user_id)}
    graph = RecordingGraph()

    with pytest.raises(AccountRestrictedException):
        await _service(db_session, graph).create_connect_request(user_id=user_id)

    assert await _rows(db_session, OAuthState, user_id) == []
    assert graph.meta_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("how", HOW_RESTRICTED)
async def test_a_callback_for_a_pre_lock_state_burns_it_and_never_reaches_meta(db_session, snapshot, how):
    """The state was minted while the user was still active (a pre-lock token); the user is restricted before
    Meta redirects back. The state must be consumed (no replay) and Meta's code must never be exchanged."""
    user_id = uuid.uuid4()
    graph = RecordingGraph()
    service = _service(db_session, graph)
    state = _state_from(await service.create_connect_request(user_id=user_id))  # still allowed

    snapshot.restricted = {str(user_id)}  # locked / deleted (tombstone) / request opened, before the callback
    with pytest.raises(AccountRestrictedException):
        await service.handle_callback(code="auth-code", state=state)

    (record,) = await _rows(db_session, OAuthState, user_id)
    assert record.used_at is not None  # burned before the refusal
    assert graph.meta_calls == []  # no code exchange, no token, no details, no webhook subscription
    assert await _rows(db_session, InstagramAccount, user_id) == []
    snapshot.restricted = set()  # even once the restriction lifts, the burned state can't be replayed
    with pytest.raises(UnauthorizedException):
        await service.handle_callback(code="auth-code", state=state)
    assert graph.meta_calls == []


@pytest.mark.asyncio
async def test_unknown_restriction_state_fails_closed_for_connect_and_callback(db_session, snapshot):
    user_id = uuid.uuid4()
    graph = RecordingGraph()
    service = _service(db_session, graph)
    state = _state_from(await service.create_connect_request(user_id=user_id))

    snapshot.restricted = None  # auth-service unreachable, nothing trusted
    with pytest.raises(RestrictionUnavailableException):
        await service.create_connect_request(user_id=user_id)
    with pytest.raises(RestrictionUnavailableException):
        await service.handle_callback(code="auth-code", state=state)

    states = await _rows(db_session, OAuthState, user_id)
    assert len(states) == 1 and states[0].used_at is not None
    assert graph.meta_calls == [] and await _rows(db_session, InstagramAccount, user_id) == []


@pytest.mark.asyncio
async def test_an_active_user_connects_and_reconnects_exactly_as_before_with_enforcement_on(db_session, snapshot):
    user_id = uuid.uuid4()
    snapshot.restricted = {str(uuid.uuid4())}  # someone else is restricted
    graph = RecordingGraph()
    service = _service(db_session, graph)

    first = await service.handle_callback(
        code="c1", state=_state_from(await service.create_connect_request(user_id=user_id)))
    again = await service.handle_callback(
        code="c2", state=_state_from(await service.create_connect_request(user_id=user_id)))

    assert first.id == again.id and again.user_id == user_id and again.connected is True
    assert graph.meta_calls.count("exchange_code") == 2 and graph.meta_calls.count("subscribe_webhooks") == 2


@pytest.mark.asyncio
async def test_a_restricted_owner_cannot_refresh_an_existing_account_but_can_list_and_disconnect_it(
    db_session, snapshot
):
    user_id = uuid.uuid4()
    graph = RecordingGraph()
    service = _service(db_session, graph)
    account = await service.handle_callback(
        code="c", state=_state_from(await service.create_connect_request(user_id=user_id)))
    graph.meta_calls.clear()

    snapshot.restricted = {str(user_id)}
    with pytest.raises(AccountRestrictedException):
        await service.refresh_profile(user_id=user_id, account_id=account.id)
    assert graph.meta_calls == []

    assert [a.id for a in await service.list_accounts(user_id=user_id)] == [account.id]  # read-only
    await service.disconnect(user_id=user_id, account_id=account.id)  # cleanup stays available
    assert graph.meta_calls == ["unsubscribe_webhooks"]
    assert (await _rows(db_session, InstagramAccount, user_id))[0].connected is False


# ----------------------------------------------------------------------------------------------- API level
_API_USERS: list[uuid.UUID] = []


def _token(user_id: uuid.UUID) -> dict[str, str]:
    s = get_settings()
    token = create_access_token(subject=str(user_id), secret_key=s.jwt_secret_key, algorithm=s.jwt_algorithm,
                                session_id=str(uuid.uuid4()), issuer=s.jwt_issuer, audience=s.jwt_audience)
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def api(snapshot):
    """The real app; Meta is the recording fake; the connect rate limit is disabled; rows are removed after."""
    import app.api.v1.oauth as oauth_router

    graph = RecordingGraph()

    def oauth_override(db: AsyncSession = Depends(get_db)) -> InstagramOAuthService:
        return _service(db, graph)

    def media_override(db: AsyncSession = Depends(get_db)) -> MediaSyncService:
        return MediaSyncService(account_repo=InstagramAccountRepository(db), media_repo=CreatorMediaRepository(db),
                                graph_client=graph)

    app.dependency_overrides[get_oauth_service] = oauth_override
    app.dependency_overrides[get_media_sync_service] = media_override
    app.dependency_overrides[oauth_router.connect_rate_limit] = lambda: None
    app.dependency_overrides[oauth_router.callback_rate_limit] = lambda: None
    with TestClient(app, follow_redirects=False) as client:
        yield client, graph, snapshot
    for dep in (get_oauth_service, get_media_sync_service, oauth_router.connect_rate_limit,
                oauth_router.callback_rate_limit):
        app.dependency_overrides.pop(dep, None)
    users = list(_API_USERS)
    _API_USERS.clear()

    async def cleanup():
        try:
            async with database.session_scope() as session:
                await session.execute(delete(InstagramAccount).where(InstagramAccount.user_id.in_(users)))
                await session.execute(delete(OAuthState).where(OAuthState.user_id.in_(users)))
        finally:
            await database.dispose()

    if users:
        import asyncio
        asyncio.run(cleanup())


def _user() -> uuid.UUID:
    user_id = uuid.uuid4()
    _API_USERS.append(user_id)
    return user_id


def _query(location: str) -> dict[str, str]:
    from urllib.parse import parse_qs, urlparse

    return {k: v[0] for k, v in parse_qs(urlparse(location).query).items()}


@pytest.mark.parametrize("how", HOW_RESTRICTED)
def test_connect_route_refuses_a_restricted_token_with_403_account_restricted(api, how):
    client, graph, snap = api
    user_id = _user()
    snap.restricted = {str(user_id)}

    response = client.post("/api/v1/oauth/connect", json={}, headers=_token(user_id))

    assert response.status_code == 403, response.text
    assert response.json()["errors"][0]["code"] == "ACCOUNT_RESTRICTED"
    assert graph.meta_calls == []


def test_connect_route_answers_503_while_restriction_state_is_unknown(api):
    client, _, snap = api
    snap.restricted = None
    response = client.post("/api/v1/oauth/connect", json={}, headers=_token(_user()))
    assert response.status_code == 503 and response.json()["errors"][0]["code"] == "TEMPORARILY_UNAVAILABLE"


@pytest.mark.parametrize("restricted, reason", [("yes", "account_restricted"), ("unknown", "temporarily_unavailable")])
def test_callback_route_redirects_with_a_reason_and_creates_nothing(api, restricted, reason):
    client, graph, snap = api
    user_id = _user()
    url = client.post("/api/v1/oauth/connect", json={}, headers=_token(user_id)).json()["data"]["authorization_url"]

    snap.restricted = {str(user_id)} if restricted == "yes" else None
    response = client.get("/api/v1/oauth/callback", params={"code": "auth-code", "state": _state_from(url)})

    assert response.status_code == 302
    assert _query(response.headers["location"]) == {"instagram": "failed", "reason": reason}
    assert graph.meta_calls == []


def test_media_sync_is_refused_for_a_restricted_owner_while_reads_stay_open(api):
    client, graph, snap = api
    user_id = _user()
    url = client.post("/api/v1/oauth/connect", json={}, headers=_token(user_id)).json()["data"]["authorization_url"]
    assert client.get("/api/v1/oauth/callback", params={"code": "c", "state": _state_from(url)}).status_code == 302
    accounts = client.get("/api/v1/accounts", headers=_token(user_id)).json()["data"]
    account_id = accounts[0]["id"]
    graph.meta_calls.clear()

    snap.restricted = {str(user_id)}
    sync = client.post(f"/api/v1/accounts/{account_id}/media/sync", headers=_token(user_id))
    refresh = client.post(f"/api/v1/accounts/{account_id}/refresh-profile", headers=_token(user_id))

    assert sync.status_code == 403 and refresh.status_code == 403
    assert graph.meta_calls == [] and graph.get_media_calls == []
    assert client.get("/api/v1/accounts", headers=_token(user_id)).status_code == 200
    assert client.get(f"/api/v1/accounts/{account_id}/media", headers=_token(user_id)).status_code == 200
