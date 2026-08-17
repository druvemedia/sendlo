"""FastAPI dependency authenticating inbound calls from `admin-service` to
the admin-scoped endpoints an owning service exposes (e.g.
`payment-service`'s `/api/v1/internal/plans`, `auth-service`'s
`/api/v1/internal/users`).

Admin Panel Phase 0 audit, Section T (as revised and approved): three
concerns are kept deliberately separate rather than collapsed into one
check.

  Authentication — is this request genuinely from admin-service?
      Answered here, by a shared credential (`ADMIN_SERVICE_CREDENTIAL`,
      env-supplied identically on admin-service and every service that
      exposes admin-scoped routes) presented as a bearer token. This is
      checked first and independently of everything else below.

  Authorization — is admin-service allowed to perform this operation?
      NOT decided here. This dependency only authenticates the caller; the
      route/service it guards is what decides whether the operation itself
      is allowed (e.g. read vs. write).

  Audit — which human admin initiated it?
      `X-Admin-User-ID` / `X-Admin-Action-ID` are carried through as audit
      context so the target service's own audit trail can record "acting
      admin X, via admin-service". They are informational only — a forged
      or missing value here still fails to *authenticate* the call, because
      the credential check happens first and does not depend on them.

Network position (no public nginx route) is still the outer perimeter, same
as the `platform-analytics` precedent — this credential is the second,
independent layer for the routes that actually mutate data.
"""

import secrets

from fastapi import Header
from pydantic import BaseModel

from sendlo_shared.exceptions import UnauthorizedException


class AdminServiceCaller(BaseModel):
    """Audit context extracted from an authenticated admin-service request.
    Trusted to be accurate only because the request already passed the
    credential check above — never itself a source of authorization."""

    admin_user_id: str
    action_id: str | None = None


def build_admin_service_auth_dependency(*, expected_credential: str):
    """Return a FastAPI dependency gating admin-scoped routes to genuine
    admin-service callers.

    `expected_credential` is the target service's own
    `ADMIN_SERVICE_CREDENTIAL` setting.
    """

    async def verify_admin_service_caller(
        authorization: str | None = Header(default=None),
        x_admin_service_identity: str | None = Header(default=None),
        x_admin_user_id: str | None = Header(default=None),
        x_admin_action_id: str | None = Header(default=None),
    ) -> AdminServiceCaller:
        if authorization is None or not authorization.startswith("Bearer "):
            raise UnauthorizedException("Missing service credential")

        presented = authorization.removeprefix("Bearer ").strip()
        if not presented or not secrets.compare_digest(presented, expected_credential):
            raise UnauthorizedException("Invalid service credential")

        if x_admin_service_identity != "admin-service":
            raise UnauthorizedException("Missing or invalid service identity")

        if not x_admin_user_id:
            raise UnauthorizedException("Missing acting admin identity")

        return AdminServiceCaller(admin_user_id=x_admin_user_id, action_id=x_admin_action_id)

    return verify_admin_service_caller


def build_service_auth_dependency(*, expected_credential: str):
    """Return a FastAPI dependency gating plain internal peer-service
    data-lookup routes — e.g. notification-service resolving a user's
    contact info to dispatch an event-triggered email, with no human admin
    involved anywhere in that call. Deliberately distinct from
    `build_admin_service_auth_dependency` above: that dependency
    additionally hardcodes the caller identity to `"admin-service"` and
    requires an acting-admin header, both of which are meaningless (and
    would have to be faked) for an unattended service-to-service lookup
    that isn't an admin action at all. Same shared-credential-as-bearer-
    token authentication, no admin-specific requirements — the target
    service still decides route-by-route which peers are allowed to call
    it, this dependency only authenticates that the caller holds the
    platform's shared internal-service credential.

    `expected_credential` is the target service's own
    `ADMIN_SERVICE_CREDENTIAL` setting, reused as-is rather than
    introducing a second shared secret — every service already has it
    configured, and it already functions as this platform's one
    "internal caller, not the public internet" credential.
    """

    async def verify_service_caller(authorization: str | None = Header(default=None)) -> None:
        if authorization is None or not authorization.startswith("Bearer "):
            raise UnauthorizedException("Missing service credential")

        presented = authorization.removeprefix("Bearer ").strip()
        if not presented or not secrets.compare_digest(presented, expected_credential):
            raise UnauthorizedException("Invalid service credential")

    return verify_service_caller
