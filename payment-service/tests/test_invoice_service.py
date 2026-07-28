"""`InvoiceService.upsert_from_payload` — create-vs-update from Razorpay's
own `invoice.paid` webhook, mirroring `invoice_url`/`invoice_number`
verbatim (no self-generated numbering, no PDF)."""

import uuid

import pytest

from app.models.enums import BillingInterval, InvoiceStatus, SubscriptionStatus
from app.models.invoice import Invoice
from app.models.plan import Plan
from app.models.subscription import Subscription
from app.repositories.invoice_repository import InvoiceRepository
from app.repositories.payment_repository import PaymentRepository
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.services.exceptions import InvoiceNotFound
from app.services.invoice_service import InvoiceService

pytestmark = pytest.mark.asyncio


def _invoice_payload(*, invoice_id: str, subscription_id: str | None = None, status: str = "paid") -> dict:
    entity = {
        "id": invoice_id,
        "invoice_number": "INV-0001",
        "amount_paid": 199900,
        "currency": "INR",
        "short_url": "https://rzp.io/invoice/abc",
        "status": status,
    }
    if subscription_id:
        entity["subscription_id"] = subscription_id
    return {"event": "invoice.paid", "payload": {"invoice": {"entity": entity}}}


def _make_service(db_session) -> InvoiceService:
    return InvoiceService(
        invoice_repo=InvoiceRepository(db_session),
        subscription_repo=SubscriptionRepository(db_session),
        payment_repo=PaymentRepository(db_session),
    )


async def test_upsert_creates_invoice_linked_to_subscription(db_session):
    plan = await PlanRepository(db_session).create(
        Plan(slug=f"p-{uuid.uuid4().hex[:8]}", name="Plan", amount=100, currency="INR", billing_interval=BillingInterval.MONTHLY)
    )
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(user_id=uuid.uuid4(), plan_id=plan.id, provider_subscription_id="sub_abc", status=SubscriptionStatus.ACTIVE)
    )
    service = _make_service(db_session)

    await service.upsert_from_payload(payload=_invoice_payload(invoice_id="inv_abc", subscription_id="sub_abc"))

    invoice = await InvoiceRepository(db_session).get_by_provider_invoice_id("inv_abc")
    assert invoice is not None
    assert invoice.subscription_id == subscription.id
    assert invoice.user_id == subscription.user_id
    assert invoice.status == InvoiceStatus.PAID
    assert invoice.provider_invoice_number == "INV-0001"
    assert invoice.invoice_url == "https://rzp.io/invoice/abc"


async def test_upsert_updates_existing_invoice_in_place(db_session):
    plan = await PlanRepository(db_session).create(
        Plan(slug=f"p-{uuid.uuid4().hex[:8]}", name="Plan", amount=100, currency="INR", billing_interval=BillingInterval.MONTHLY)
    )
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(user_id=uuid.uuid4(), plan_id=plan.id, provider_subscription_id="sub_xyz", status=SubscriptionStatus.ACTIVE)
    )
    service = _make_service(db_session)
    await service.upsert_from_payload(
        payload=_invoice_payload(invoice_id="inv_xyz", subscription_id="sub_xyz", status="issued")
    )

    first = await InvoiceRepository(db_session).get_by_provider_invoice_id("inv_xyz")
    assert first.status == InvoiceStatus.ISSUED

    await service.upsert_from_payload(payload=_invoice_payload(invoice_id="inv_xyz", subscription_id="sub_xyz"))
    second = await InvoiceRepository(db_session).get_by_provider_invoice_id("inv_xyz")
    assert second.id == first.id
    assert second.status == InvoiceStatus.PAID


async def test_upsert_skips_orphan_invoice_with_no_attributable_user(db_session):
    service = _make_service(db_session)
    await service.upsert_from_payload(payload=_invoice_payload(invoice_id="inv_orphan", subscription_id="sub_unknown"))

    invoice = await InvoiceRepository(db_session).get_by_provider_invoice_id("inv_orphan")
    assert invoice is None


async def test_get_invoice_ownership_check(db_session):
    invoice = await InvoiceRepository(db_session).create(
        Invoice(user_id=uuid.uuid4(), provider_invoice_id="inv_own", amount=100, currency="INR")
    )
    service = _make_service(db_session)

    with pytest.raises(InvoiceNotFound):
        await service.get_invoice(user_id=uuid.uuid4(), invoice_id=invoice.id)
