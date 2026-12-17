"""`/api/v1/internal/otp/*` — OTP send/verify for admin-service.

admin-service owns admin identity but has no SMS or email sender, so it
borrows this service's `OtpService` over the internal service-credential
mechanism every other `/api/v1/internal/*` route uses.

Only the `admin_email` and `admin_phone` channels are reachable here. They
are separate Redis namespaces from every creator-facing channel, so an
admin's code and a creator's code for the same email or number can never be
used for each other. `auth.users` is never queried: whether an identifier
may receive a code is decided by admin-service and passed as `deliver`.

Not registered in nginx's public ingress — internal-network-only, gated by
`get_admin_service_caller` (the shared `ADMIN_SERVICE_CREDENTIAL`).
"""

from fastapi import APIRouter, Depends

from app.api.deps import get_admin_service_caller, otp_service
from app.schemas.internal_otp import InternalOtpRequestRequest, InternalOtpVerifyRequest
from sendlo_shared.exceptions import RateLimitException, UnauthorizedException, ValidationException
from sendlo_shared.responses import success_response
from sendlo_shared.security import AdminServiceCaller
from sendlo_shared.validators import normalize_email, normalize_phone

router = APIRouter()


def _normalize(channel: str, identifier: str) -> str:
    return normalize_phone(identifier) if channel == "admin_phone" else normalize_email(identifier)


@router.post("/otp/request")
async def request_otp(
    payload: InternalOtpRequestRequest,
    _caller: AdminServiceCaller = Depends(get_admin_service_caller),
) -> dict:
    # Always in the background, so the response time cannot tell a real send
    # from a decoy. `RateLimitException` (429) passes through unchanged.
    await otp_service.request(
        channel=payload.channel,
        identifier=_normalize(payload.channel, payload.identifier),
        ip_address=payload.ip_address,
        deliver=payload.deliver,
        background=True,
    )
    return success_response(message="Verification code requested")


@router.post("/otp/verify")
async def verify_otp(
    payload: InternalOtpVerifyRequest,
    _caller: AdminServiceCaller = Depends(get_admin_service_caller),
) -> dict:
    # `OtpService.verify` raises `UnauthorizedException` for a wrong/expired
    # code — deliberately NOT re-raised as-is here. Admin-service's
    # `ServiceClient` treats any 401 from a downstream service as "our own
    # service credential was rejected", so a routine "wrong code" would be
    # misreported as a credential failure. It becomes a 422, whose `errors`
    # (only those) `ServiceClient` passes through.
    try:
        await otp_service.verify(
            channel=payload.channel, identifier=_normalize(payload.channel, payload.identifier), code=payload.code
        )
    except (UnauthorizedException, RateLimitException) as exc:
        raise ValidationException(
            "Code verification failed", errors=[{"field": "code", "message": exc.message, **exc.errors[0]}]
        ) from exc
    return success_response(message="Code verified")
