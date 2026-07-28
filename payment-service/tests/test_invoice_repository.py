"""Integration tests for `InvoiceRepository`."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.exc import IntegrityError

from app.models.invoice import Invoice
from app.repositories.invoice_repository import InvoiceRepository

pytestmark = pytest.mark.asyncio


async def test_create_and_get_by_provider_invoice_id(db_session):
    repo = InvoiceRepository(db_session)
    invoice = await repo.create(
        Invoice(user_id=uuid.uuid4(), provider_invoice_id="inv_abc", amount=100, currency="INR")
    )

    fetched = await repo.get_by_provider_invoice_id("inv_abc")
    assert fetched is not None
    assert fetched.id == invoice.id


async def test_list_for_user_orders_newest_first(db_session):
    """`created_at` uses `server_default=func.now()`, stable for the whole
    transaction (unlike `clock_timestamp()`) — explicit timestamps avoid a
    tie between rows created in this same single-transaction test."""
    repo = InvoiceRepository(db_session)
    user_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    first = await repo.create(
        Invoice(
            user_id=user_id, provider_invoice_id=f"inv_{uuid.uuid4().hex[:8]}", amount=100, currency="INR",
            created_at=now - timedelta(seconds=1),
        )
    )
    second = await repo.create(
        Invoice(user_id=user_id, provider_invoice_id=f"inv_{uuid.uuid4().hex[:8]}", amount=200, currency="INR", created_at=now)
    )

    invoices = await repo.list_for_user(user_id)
    assert [i.id for i in invoices] == [second.id, first.id]


async def test_provider_invoice_id_unique_constraint(db_session):
    repo = InvoiceRepository(db_session)
    await repo.create(Invoice(user_id=uuid.uuid4(), provider_invoice_id="inv_dup", amount=100, currency="INR"))

    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            await repo.create(Invoice(user_id=uuid.uuid4(), provider_invoice_id="inv_dup", amount=100, currency="INR"))
