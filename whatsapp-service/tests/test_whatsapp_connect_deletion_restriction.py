"""H1 / H-A (2026-11-24): a restricted account — locked by a manual admin hard
delete, deleted and kept in the snapshot by auth-service's tombstone, or with an
open self-service deletion request — can't connect a WhatsApp number
(`POST /whatsapp/accounts/connect`) or queue a reply
(`POST /whatsapp/conversations/{id}/messages`). The connect check runs BEFORE
the credentials are sent to Meta for validation or stored, so nothing is
validated, created or refreshed. Unknown restriction state fails closed (503).

Before this, a still-valid access token issued before the lock could connect a
number after the hard delete's whatsapp step had run, and the stored System User
token (plus every inbound message) then outlived the deleted identity.

Real gate (enabled, `refresh_after_seconds=0`, in-memory snapshot fetcher in
auth-service's role); Meta is `FakeWhatsAppClient`, which records every call.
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

import app.api.v1.accounts as accounts_router
import app.core.account_restriction as account_restriction
from app.api.deps import get_account_service
from app.core.config import get_settings
from app.db.session import database, get_db
from app.main import app
from app.models.account_restriction_snapshot import account_restriction_snapshot
from app.models.whatsapp_account import WhatsAppAccount
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.services.account_service import WhatsAppAccountService
from sendlo_shared.account_restrictions import (
    AccountRestrictedException,
    AccountRestrictionGate,
    RestrictionUnavailableException,
)
from sendlo_shared.security import create_access_token
from tests.fake_whatsapp_client import FakeWhatsAppClient

HOW_RESTRICTED = ["locked-by-hard-delete", "deleted-tombstoned", "self-service-request-open"]


class Snapshot:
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


@pytest.fixture
def snapshot(monkeypatch) -> Snapshot:
    snap = Snapshot()
    gate = AccountRestrictionGate(table=account_restriction_snapshot, session_factory=_no_table,
                                  fetch_snapshot=snap.fetch, enabled=True,
                                  refresh_after_seconds=0.0, max_staleness_seconds=0.0)
    monkeypatch.setattr(account_restriction, "restriction_gate", gate)
    return snap


def _service(db_session, client: FakeWhatsAppClient) -> WhatsAppAccountService:
    return WhatsAppAccountService(accounts_repo=WhatsAppAccountRepository(db_session), whatsapp_client=client)


async def _accounts_of(db_session, user_id):
    return list(await db_session.scalars(select(WhatsAppAccount).where(WhatsAppAccount.user_id == user_id)))


def _phone() -> str:
    return f"phone-{uuid.uuid4().hex[:10]}"


# ------------------------------------------------------------------------------------------- service level
@pytest.mark.asyncio
@pytest.mark.parametrize("how", HOW_RESTRICTED)
async def test_a_restricted_user_cannot_connect_and_meta_is_never_asked(db_session, snapshot, how):
    user_id = uuid.uuid4()
    snapshot.restricted = {str(user_id)}
    client = FakeWhatsAppClient()

    with pytest.raises(AccountRestrictedException):
        await _service(db_session, client).connect(user_id=user_id, waba_id="waba", phone_number_id=_phone(),
                                                   access_token="system-user-token")

    assert client.get_phone_number_details_calls == []  # the credentials never left Sendlo
    assert await _accounts_of(db_session, user_id) == []


@pytest.mark.asyncio
async def test_a_restricted_user_cannot_refresh_an_existing_connection_either(db_session, snapshot):
    """Re-submitting the same number would refresh the stored token: refused like a new connection."""
    user_id, phone = uuid.uuid4(), _phone()
    client = FakeWhatsAppClient()
    service = _service(db_session, client)
    account = await service.connect(user_id=user_id, waba_id="waba", phone_number_id=phone, access_token="old-token")

    snapshot.restricted = {str(user_id)}
    with pytest.raises(AccountRestrictedException):
        await service.connect(user_id=user_id, waba_id="waba", phone_number_id=phone, access_token="new-token")

    assert len(client.get_phone_number_details_calls) == 1
    await db_session.refresh(account)
    assert account.access_token == "old-token"


@pytest.mark.asyncio
async def test_unknown_restriction_state_fails_closed(db_session, snapshot):
    user_id = uuid.uuid4()
    snapshot.restricted = None
    client = FakeWhatsAppClient()

    with pytest.raises(RestrictionUnavailableException):
        await _service(db_session, client).connect(user_id=user_id, waba_id="waba", phone_number_id=_phone(),
                                                   access_token="t")

    assert client.get_phone_number_details_calls == [] and await _accounts_of(db_session, user_id) == []


@pytest.mark.asyncio
async def test_an_active_user_connects_reconnects_and_a_restricted_one_can_still_disconnect(db_session, snapshot):
    user_id, phone = uuid.uuid4(), _phone()
    snapshot.restricted = {str(uuid.uuid4())}  # someone else
    client = FakeWhatsAppClient()
    service = _service(db_session, client)

    first = await service.connect(user_id=user_id, waba_id="waba", phone_number_id=phone, access_token="t1")
    again = await service.connect(user_id=user_id, waba_id="waba", phone_number_id=phone, access_token="t2")
    assert first.id == again.id and again.connected is True

    snapshot.restricted = {str(user_id)}
    await service.disconnect(user_id=user_id, account_id=again.id)  # cleanup stays available
    assert (await _accounts_of(db_session, user_id))[0].connected is False


# ----------------------------------------------------------------------------------------------- API level
_API_USERS: list[uuid.UUID] = []


def _token(user_id: uuid.UUID) -> dict[str, str]:
    s = get_settings()
    token = create_access_token(subject=str(user_id), secret_key=s.jwt_secret_key, algorithm=s.jwt_algorithm,
                                session_id=str(uuid.uuid4()), issuer=s.jwt_issuer, audience=s.jwt_audience)
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def api(snapshot):
    client_fake = FakeWhatsAppClient()

    def override(db: AsyncSession = Depends(get_db)) -> WhatsAppAccountService:
        return _service(db, client_fake)

    app.dependency_overrides[get_account_service] = override
    app.dependency_overrides[accounts_router.connect_rate_limit] = lambda: None
    with TestClient(app) as client:
        yield client, client_fake, snapshot
    app.dependency_overrides.pop(get_account_service, None)
    app.dependency_overrides.pop(accounts_router.connect_rate_limit, None)
    users = list(_API_USERS)
    _API_USERS.clear()

    async def cleanup():
        try:
            async with database.session_scope() as session:
                await session.execute(delete(WhatsAppAccount).where(WhatsAppAccount.user_id.in_(users)))
        finally:
            await database.dispose()

    if users:
        import asyncio
        asyncio.run(cleanup())


def _user() -> uuid.UUID:
    user_id = uuid.uuid4()
    _API_USERS.append(user_id)
    return user_id


def _connect(client, user_id):
    return client.post("/api/v1/whatsapp/accounts/connect", headers=_token(user_id),
                       json={"waba_id": "waba", "phone_number_id": _phone(), "access_token": "system-user-token"})


@pytest.mark.parametrize("how", HOW_RESTRICTED)
def test_connect_route_refuses_a_restricted_token(api, how):
    client, fake, snap = api
    user_id = _user()
    snap.restricted = {str(user_id)}

    response = _connect(client, user_id)

    assert response.status_code == 403, response.text
    assert response.json()["errors"][0]["code"] == "ACCOUNT_RESTRICTED"
    assert fake.get_phone_number_details_calls == []


def test_connect_route_answers_503_while_restriction_state_is_unknown_and_works_for_an_active_user(api):
    client, fake, snap = api
    snap.restricted = None
    unknown = _connect(client, _user())
    assert unknown.status_code == 503 and unknown.json()["errors"][0]["code"] == "TEMPORARILY_UNAVAILABLE"

    snap.restricted = set()
    assert _connect(client, _user()).status_code == 200
    assert len(fake.get_phone_number_details_calls) == 1


def test_queueing_a_reply_is_refused_for_a_restricted_owner_but_reads_and_cleanup_stay_open(api):
    """The gate runs before the conversation lookup: a restricted owner gets 403, an active one the usual 404 for
    a conversation that doesn't exist — so the 403 is the restriction, nothing else."""
    client, _, snap = api
    user_id = _user()
    path = f"/api/v1/whatsapp/conversations/{uuid.uuid4()}"
    body = {"text": "hello", "idempotency_key": str(uuid.uuid4())}

    snap.restricted = set()
    assert client.post(f"{path}/messages", json=body, headers=_token(user_id)).status_code == 404

    snap.restricted = {str(user_id)}
    refused = client.post(f"{path}/messages", json=body, headers=_token(user_id))
    assert refused.status_code == 403 and refused.json()["errors"][0]["code"] == "ACCOUNT_RESTRICTED"
    assert client.get("/api/v1/whatsapp/accounts", headers=_token(user_id)).status_code == 200
    assert client.get("/api/v1/whatsapp/conversations", headers=_token(user_id)).status_code == 200
    assert client.post(f"{path}/read", headers=_token(user_id)).status_code == 404  # not gated: no 403
    assert client.post(f"/api/v1/whatsapp/accounts/{uuid.uuid4()}/disconnect",
                       headers=_token(user_id)).status_code == 404  # cleanup open
