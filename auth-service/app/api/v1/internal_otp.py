"""`/api/v1/internal/otp/*` — generic email-OTP send/verify, admin-scoped.

Consumed exclusively by admin-service for its own password-reset flow
(Admin Panel Phase 1.1 hardening, Phase 4 — the audit's investigation
concluded this is cleaner than extracting `OtpService` into shared-lib or
duplicating OTP logic in admin-service: it reuses the EXISTING `otp_service`
singleton unchanged, over the same internal service-credential mechanism
every other `/api/v1/internal/*` route already uses).

Deliberately identifier-agnostic and admin-agnostic: this uses a dedicated
`channel="admin_email"`, distinct from the `"email"` channel auth-service's
own creator-facing `/auth/password/forgot`/`/reset` uses — both services
share one physical Redis, so without a distinct channel, an admin's reset
and a creator's reset for the same email address would collide on the same
Redis keys (`otp:{channel}:{identifier}`). Auth-service never learns that
the identifier belongs to an admin; it only ever sees an email string and
reports back whether a code was sent / whether a presented code was
correct. `auth.users` is never queried by either route below.

Not registered in nginx's public ingress — internal-network-only, gated by
`get_admin_service_caller` (the shared `ADMIN_SERVICE_CREDENTIAL`), same
trust boundary as `internal_users.py`.
"""

from fastapi import APIRouter, Depends

from app.api.deps import get_admin_service_caller, otp_service
from app.schemas.internal_otp import InternalOtpRequestRequest, InternalOtpVerifyRequest
from sendlo_shared.exceptions import RateLimitException, UnauthorizedException, ValidationException
from sendlo_shared.responses import success_response
from sendlo_shared.security import AdminServiceCaller

router = APIRouter()

ADMIN_EMAIL_CHANNEL = "admin_email"


@router.post("/otp/request")
async def request_otp(
    payload: InternalOtpRequestRequest,
    _caller: AdminServiceCaller = Depends(get_admin_service_caller),
) -> dict:
    # No `ip_address` forwarded — the IP reaching this endpoint is
    # admin-service's own container IP (meaningless for per-requester rate
    # limiting), and `OtpService.request`'s per-identifier cooldown/daily
    # cap already bounds abuse per email without it.
    #
    # `RateLimitException` is re-raised as-is (429 is unambiguous — it
    # never collides with the service-credential's own 401/403 meaning).
    await otp_service.request(channel=ADMIN_EMAIL_CHANNEL, identifier=payload.identifier)
    return success_response(message="Verification code sent")


@router.post("/otp/verify")
async def verify_otp(
    payload: InternalOtpVerifyRequest,
    _caller: AdminServiceCaller = Depends(get_admin_service_caller),
) -> dict:
    # `OtpService.verify` raises `UnauthorizedException` for a wrong/expired
    # code — deliberately NOT re-raised as-is here. Admin-service's
    # `ServiceClient` treats any 401 from a downstream service as "our own
    # service credential was rejected" (a systemic/security condition), so
    # letting a routine "wrong code" collide with that would misreport a
    # normal user-facing outcome as a credential failure. Re-raised as a
    # 422 instead, which `ServiceClient` already passes through with the
    # original message intact.
    try:
        await otp_service.verify(channel=ADMIN_EMAIL_CHANNEL, identifier=payload.identifier, code=payload.code)
    except (UnauthorizedException, RateLimitException) as exc:
        # Structured `errors`, not just `message` — admin-service's
        # `ServiceClient` only forwards the `errors` list on a 422, not the
        # top-level message (see that module's own generic mapping).
        raise ValidationException(
            "Code verification failed", errors=[{"field": "code", "message": exc.message}]
        ) from exc
    return success_response(message="Code verified")
