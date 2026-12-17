"""Sendlo V1.1 account deletion — creator (JWT) and public (OTP) routes.

Mounted under `/auth` (so the existing nginx `/api/v1/auth/` location
already serves them; no ingress change). Every route here is gated by
`require_account_deletion_enabled`: with `ACCOUNT_DELETION_ENABLED` off
(the default) they all return 404.

Creator, in-app (`/auth/me/deletion-request*`): re-verification by a
deletion-scoped OTP sent to the account's mobile number (or email).

Public (`/auth/public/deletion-request*`), for users who no longer have the
app or whose sessions were revoked at submission (Google Play's web
deletion-resource requirement): OTP proves control of the email/phone and
yields a short-lived `deletion_token`, sent back as the `X-Deletion-Token`
header. `/otp` never reveals whether an account exists.

Both create routes refuse a NEW request with 503 `TEMPORARILY_UNAVAILABLE`
while any gated service doesn't confirm that it enforces account restrictions
(audit AD-05). `/otp`, `/verify`, status and cancel don't depend on that: a
user with an open request must always be able to cancel it.

Spec: docs/audits/ACCOUNT_DELETION_FINAL_AUDIT.md §4.1, §5.1.
"""

import uuid

from fastapi import APIRouter, Depends, Header, Request, Response, status

from app.api.deps import get_account_deletion_service, get_current_user_id, require_account_deletion_enabled
from app.core.config import get_settings
from app.core.redis import redis_client
from app.schemas.account_deletion import (
    DeletionRequestView,
    InAppDeletionRequest,
    PublicDeletionCreateRequest,
    PublicDeletionOtpRequest,
    PublicDeletionVerifyRequest,
)
from app.services.account_deletion_service import AccountDeletionService
from app.services.deletion_copy import info as deletion_info
from sendlo_shared.redis import build_rate_limit_dependency
from sendlo_shared.responses import success_response

settings = get_settings()
router = APIRouter()

deletion_otp_rate_limit = build_rate_limit_dependency(
    redis_client, limit=10, window_seconds=60, scope="auth-deletion-otp"
)
deletion_action_rate_limit = build_rate_limit_dependency(
    redis_client, limit=30, window_seconds=60, scope="auth-deletion-action"
)

_GATED = [Depends(require_account_deletion_enabled)]


def _client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def _created_response(response: Response, snapshot, created: bool) -> dict:
    response.status_code = status.HTTP_202_ACCEPTED if created else status.HTTP_200_OK
    return success_response(
        data=DeletionRequestView.from_snapshot(snapshot).model_dump(mode="json"),
        message="Account deletion requested" if created else "An account deletion request is already open",
    )


# ------------------------------------------------------------------
# Creator, in-app
# ------------------------------------------------------------------
@router.post(
    "/me/deletion-request/otp",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[*_GATED, Depends(deletion_otp_rate_limit)],
)
async def request_in_app_reverification_otp(
    request: Request,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: AccountDeletionService = Depends(get_account_deletion_service),
) -> dict:
    """Sends a deletion-scoped code to the account's verified mobile number,
    or to its email when it has none. `data` says which one was used."""
    target = await service.request_reverification_otp(user_id=user_id, ip_address=_client_ip(request))
    return success_response(message="A verification code was sent", data=target)


@router.post("/me/deletion-request", dependencies=[*_GATED, Depends(deletion_action_rate_limit)])
async def create_in_app_deletion_request(
    payload: InAppDeletionRequest,
    response: Response,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: AccountDeletionService = Depends(get_account_deletion_service),
) -> dict:
    """202 + the new request, or 200 + the already-open request. The user
    is always derived from the JWT `sub` — never from the request body.
    On creation every session is revoked; status/cancel continue through
    the public OTP flow."""
    snapshot, created = await service.create_for_current_user(
        user_id=user_id, otp_code=payload.otp_code, reason=payload.reason
    )
    return _created_response(response, snapshot, created)


# ------------------------------------------------------------------
# Public, OTP-verified
# ------------------------------------------------------------------
@router.post(
    "/public/deletion-request/otp",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[*_GATED, Depends(deletion_otp_rate_limit)],
)
async def request_public_deletion_otp(
    payload: PublicDeletionOtpRequest,
    request: Request,
    service: AccountDeletionService = Depends(get_account_deletion_service),
) -> dict:
    await service.public_request_otp(identifier=payload.identifier, ip_address=_client_ip(request))
    return success_response(message="If an account exists, a verification code was sent")


@router.post("/public/deletion-request/verify", dependencies=[*_GATED, Depends(deletion_otp_rate_limit)])
async def verify_public_deletion_otp(
    payload: PublicDeletionVerifyRequest,
    service: AccountDeletionService = Depends(get_account_deletion_service),
) -> dict:
    token = await service.public_verify(identifier=payload.identifier, code=payload.code)
    return success_response(
        data={"deletion_token": token, "expires_in": settings.account_deletion_session_ttl_seconds},
        message="Verified",
    )


@router.get("/public/deletion-request", dependencies=[*_GATED, Depends(deletion_action_rate_limit)])
async def get_public_deletion_request(
    x_deletion_token: str | None = Header(default=None),
    service: AccountDeletionService = Depends(get_account_deletion_service),
) -> dict:
    snapshot = await service.public_status(token=x_deletion_token)
    return success_response(
        data={"request": DeletionRequestView.from_snapshot(snapshot).model_dump(mode="json") if snapshot else None}
    )


@router.post("/public/deletion-request", dependencies=[*_GATED, Depends(deletion_action_rate_limit)])
async def create_public_deletion_request(
    payload: PublicDeletionCreateRequest,
    response: Response,
    x_deletion_token: str | None = Header(default=None),
    service: AccountDeletionService = Depends(get_account_deletion_service),
) -> dict:
    snapshot, created = await service.public_create(token=x_deletion_token, reason=payload.reason)
    return _created_response(response, snapshot, created)


@router.post("/public/deletion-request/cancel", dependencies=[*_GATED, Depends(deletion_action_rate_limit)])
async def cancel_public_deletion_request(
    x_deletion_token: str | None = Header(default=None),
    service: AccountDeletionService = Depends(get_account_deletion_service),
) -> dict:
    """409 (with the current status) once `cancel_until` has passed by the
    database clock, or if deletion already started / a decision won."""
    snapshot = await service.public_cancel(token=x_deletion_token)
    return success_response(
        data=DeletionRequestView.from_snapshot(snapshot).model_dump(mode="json"),
        message="Account deletion request cancelled",
    )


@router.get("/public/deletion-request/info", dependencies=[*_GATED, Depends(deletion_action_rate_limit)])
async def get_public_deletion_info() -> dict:
    """V1.1.4: what deletion means — timeline (7-day cancellation, 14-day
    review, approval never shortens the window), billing, every data
    category with its outcome (deleted / retained / blocked on D6) and the
    configurable retention notice. Identical for everyone; no account data.
    The in-app screen, the public page and the emails all render this."""
    return success_response(data=deletion_info(settings))
