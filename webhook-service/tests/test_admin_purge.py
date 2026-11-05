"""Sendlo V1.1.3 — webhook-service account-deletion purge
(`POST /api/v1/internal/events/purge`): raw Meta events of the given
receiving Instagram accounts / WhatsApp numbers only. An empty selector
deletes NOTHING (never "everything")."""

import hashlib
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.models.event import Event
from app.services.admin_purge_service import AdminPurgeService


def _event(**kw) -> Event:
    return Event(
        meta_field=kw.pop("meta_field", "comments"),
        payload={"text": "third-party message"},
        payload_fingerprint=hashlib.sha256(uuid.uuid4().bytes).hexdigest(),
        **kw,
    )


async def _count(db_session, **filters) -> int:
    stmt = select(func.count()).select_from(Event)
    for column, value in filters.items():
        stmt = stmt.where(getattr(Event, column) == value)
    return await db_session.scalar(stmt)


@pytest.mark.asyncio
async def test_purge_deletes_only_the_given_accounts_events_and_empty_selector_deletes_nothing(db_session):
    ig, other_ig = f"ig-{uuid.uuid4().hex[:8]}", f"ig-{uuid.uuid4().hex[:8]}"
    phone, other_phone = f"pn-{uuid.uuid4().hex[:8]}", f"pn-{uuid.uuid4().hex[:8]}"
    db_session.add_all([
        _event(instagram_user_id=ig, comment_text="hi"),
        _event(instagram_user_id=ig, meta_field="messages", message_text="dm"),
        _event(meta_field="whatsapp_messages", whatsapp_phone_number_id=phone, whatsapp_message_text="hello"),
        _event(instagram_user_id=other_ig),
        _event(meta_field="whatsapp_messages", whatsapp_phone_number_id=other_phone),
    ])
    await db_session.flush()
    service = AdminPurgeService(session=db_session)

    nothing = await service.purge_events(instagram_user_ids=[], whatsapp_phone_number_ids=[""])
    assert nothing["webhook_events_deleted"] == 0
    assert await _count(db_session, instagram_user_id=other_ig) == 1

    result = await service.purge_events(instagram_user_ids=[ig], whatsapp_phone_number_ids=[phone])
    assert result == {"webhook_events_deleted": 3, "instagram_accounts_matched": 1, "whatsapp_numbers_matched": 1}
    assert await _count(db_session, instagram_user_id=ig) == 0
    assert await _count(db_session, whatsapp_phone_number_id=phone) == 0
    assert await _count(db_session, instagram_user_id=other_ig) == 1
    assert await _count(db_session, whatsapp_phone_number_id=other_phone) == 1

    again = await service.purge_events(instagram_user_ids=[ig], whatsapp_phone_number_ids=[phone])
    assert again["webhook_events_deleted"] == 0


def test_route_requires_credential_and_rejects_unknown_fields():
    from app.core.config import get_settings
    from app.main import app

    s = get_settings()
    headers = {"Authorization": f"Bearer {s.admin_service_credential}", "X-Admin-Service-Identity": "admin-service",
               "X-Admin-User-ID": "system"}
    with TestClient(app) as client:
        assert client.post("/api/v1/internal/events/purge", json={}).status_code == 401
        assert client.post("/api/v1/internal/events/purge", json={"user_id": "x"}, headers=headers).status_code == 422
        r = client.post(
            "/api/v1/internal/events/purge", json={"instagram_user_ids": [f"none-{uuid.uuid4().hex}"]}, headers=headers
        )
        assert r.status_code == 200 and r.json()["data"]["webhook_events_deleted"] == 0
