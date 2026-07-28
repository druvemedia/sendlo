"""`/invoices` route — read-only history, mirrored from Razorpay's own
Invoice objects (`InvoiceService.upsert_from_payload`)."""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_current_user_id, get_invoice_service
from app.schemas.invoice import InvoiceResponse
from app.services.invoice_service import InvoiceService
from sendlo_shared.responses import success_response

router = APIRouter()


@router.get("")
async def list_invoices(
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: InvoiceService = Depends(get_invoice_service),
) -> dict:
    invoices = await service.list_invoices(user_id=user_id)
    return success_response(data=[InvoiceResponse.model_validate(i).model_dump(mode="json") for i in invoices])
