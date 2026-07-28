"""Invoice history. `upsert_from_payload` keeps a local read-model mirror of
Razorpay's own Invoice objects in sync from `invoice.paid` webhooks — never
generates our own invoice numbering or a PDF, stores Razorpay's
`invoice_url`/`invoice_number` verbatim (see plan deviation on the
`invoices` table). Not one of the milestone's published events — purely an
internal read-model for `GET /invoices`.
"""

import uuid
from datetime import datetime, timezone

from app.models.enums import InvoiceStatus
from app.models.invoice import Invoice
from app.repositories.invoice_repository import InvoiceRepository
from app.repositories.payment_repository import PaymentRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.services.exceptions import InvoiceNotFound


def _extract_invoice_entity(payload: dict) -> dict:
    return payload.get("payload", {}).get("invoice", {}).get("entity", {})


class InvoiceService:
    def __init__(
        self,
        *,
        invoice_repo: InvoiceRepository,
        subscription_repo: SubscriptionRepository,
        payment_repo: PaymentRepository,
    ) -> None:
        self._invoices = invoice_repo
        self._subscriptions = subscription_repo
        self._payments = payment_repo

    async def get_invoice(self, *, user_id: uuid.UUID, invoice_id: uuid.UUID) -> Invoice:
        invoice = await self._invoices.get_by_id(invoice_id)
        if invoice is None or invoice.user_id != user_id:
            raise InvoiceNotFound()
        return invoice

    async def list_invoices(self, *, user_id: uuid.UUID) -> list[Invoice]:
        return await self._invoices.list_for_user(user_id)

    async def upsert_from_payload(self, *, payload: dict) -> None:
        entity = _extract_invoice_entity(payload)
        provider_invoice_id = entity.get("id")
        if not provider_invoice_id:
            return

        subscription = None
        provider_subscription_id = entity.get("subscription_id")
        if provider_subscription_id:
            subscription = await self._subscriptions.get_by_provider_subscription_id(provider_subscription_id)

        payment = None
        provider_payment_id = entity.get("payment_id")
        if provider_payment_id:
            payment = await self._payments.get_by_provider_payment_id(provider_payment_id)

        invoice = await self._invoices.get_by_provider_invoice_id(provider_invoice_id)
        paid_at = datetime.now(timezone.utc) if entity.get("status") == "paid" else None

        if invoice is None:
            user_id = subscription.user_id if subscription else (payment.user_id if payment else None)
            if user_id is None:
                # Nothing to attribute this invoice to yet — skip rather
                # than create an orphan row; a later delivery (or the
                # accompanying payment/subscription webhook) will have it.
                return
            invoice = Invoice(
                user_id=user_id,
                subscription_id=subscription.id if subscription else None,
                payment_id=payment.id if payment else None,
                provider_invoice_id=provider_invoice_id,
                provider_invoice_number=entity.get("invoice_number"),
                amount=entity.get("amount_paid") or entity.get("amount", 0),
                currency=entity.get("currency", "INR"),
                invoice_url=entity.get("short_url"),
                issued_at=datetime.now(timezone.utc),
                paid_at=paid_at,
                status=InvoiceStatus.PAID if paid_at else InvoiceStatus.ISSUED,
            )
            await self._invoices.create(invoice)
        else:
            invoice.provider_invoice_number = entity.get("invoice_number") or invoice.provider_invoice_number
            invoice.invoice_url = entity.get("short_url") or invoice.invoice_url
            if paid_at is not None:
                invoice.paid_at = paid_at
                invoice.status = InvoiceStatus.PAID
            await self._invoices.save(invoice)
