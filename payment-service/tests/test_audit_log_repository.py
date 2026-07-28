"""Integration tests for `AuditLogRepository` (plan deviation #10)."""

import uuid

import pytest

from app.repositories.audit_log_repository import AuditLogRepository

pytestmark = pytest.mark.asyncio


async def test_record_and_list_for_entity(db_session):
    repo = AuditLogRepository(db_session)
    entity_id = uuid.uuid4()

    await repo.record(
        entity_type="subscription", entity_id=entity_id, action="subscription.created", payload={"status": "PENDING"}
    )
    await repo.record(
        entity_type="subscription", entity_id=entity_id, action="subscription.activated", payload={"status": "ACTIVE"}
    )

    entries = await repo.list_for_entity(entity_type="subscription", entity_id=entity_id)
    assert [e.action for e in entries] == ["subscription.created", "subscription.activated"]


async def test_list_for_entity_does_not_leak_across_entities(db_session):
    repo = AuditLogRepository(db_session)
    await repo.record(entity_type="payment", entity_id=uuid.uuid4(), action="payment.captured", payload={})

    entries = await repo.list_for_entity(entity_type="payment", entity_id=uuid.uuid4())
    assert entries == []
