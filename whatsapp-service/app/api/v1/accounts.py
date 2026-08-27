"""`/whatsapp/accounts/*` routes — manual connection flow (Phase 1A).

Every route here is authenticated (a Sendlo user must be logged in) —
unlike instagram-service/gmb-service's OAuth callback, there is no
Meta-initiated browser redirect to handle: the user submits their own
System User access token, WABA id, and phone_number_id directly.
"""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_account_service, get_current_user_id
from app.core.config import get_settings
from app.core.redis import redis_client
from app.schemas.whatsapp_account import ConnectRequest, WhatsAppAccountResponse
from app.services.account_service import WhatsAppAccountService
from sendlo_shared.redis import build_rate_limit_dependency
from sendlo_shared.responses import success_response

router = APIRouter()
settings = get_settings()

# A manual-connect endpoint accepts a bearer token straight in the request
# body — rate-limited the same way gmb-service/auth-service rate-limit
# other credential-bearing endpoints, to slow down credential-stuffing
# attempts against this route.
connect_rate_limit = build_rate_limit_dependency(
    redis_client, limit=10, window_seconds=60, scope="whatsapp-accounts-connect"
)


@router.post("/whatsapp/accounts/connect", dependencies=[Depends(connect_rate_limit)])
async def connect(
    payload: ConnectRequest,
    user_id: uuid.UUID = Depends(get_current_user_id),
    account_service: WhatsAppAccountService = Depends(get_account_service),
) -> dict:
    """Connect a WhatsApp Business phone number using a manually-obtained
    System User access token. Validates the credentials against the Cloud
    API before persisting anything. `WhatsAppCredentialsInvalidError` (bad
    token/phone_number_id) and `ConflictException` (number already
    connected elsewhere) propagate to the shared `AppException` handler,
    which logs and maps them to their declared status codes — same as
    every other service's non-callback connect routes.
    """
    account = await account_service.connect(
        user_id=user_id,
        waba_id=payload.waba_id,
        phone_number_id=payload.phone_number_id,
        access_token=payload.access_token,
    )
    return success_response(
        data=WhatsAppAccountResponse.model_validate(account).model_dump(mode="json"),
        message="WhatsApp account connected",
    )


@router.get("/whatsapp/accounts")
async def list_accounts(
    user_id: uuid.UUID = Depends(get_current_user_id),
    account_service: WhatsAppAccountService = Depends(get_account_service),
) -> dict:
    """List the authenticated user's connected WhatsApp accounts."""
    accounts = await account_service.list_accounts(user_id=user_id)
    return success_response(
        data=[WhatsAppAccountResponse.model_validate(a).model_dump(mode="json") for a in accounts]
    )


@router.post("/whatsapp/accounts/{account_id}/disconnect")
async def disconnect(
    account_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    account_service: WhatsAppAccountService = Depends(get_account_service),
) -> dict:
    """Disconnect one of the authenticated user's WhatsApp accounts."""
    await account_service.disconnect(user_id=user_id, account_id=account_id)
    return success_response(message="WhatsApp account disconnected")
