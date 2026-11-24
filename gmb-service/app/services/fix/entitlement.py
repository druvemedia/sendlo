"""GMB-AUTOFIX-P2: the paid-plan gate (owner decision D6). Fail-closed, read-only.

Reads the shared `entitlement:{user_id}` Redis cache that payment-service events populate (written by the
existing automation-service and instagram-service cache consumers; gmb-service adds no consumer). Uses ONLY
`sendlo_shared.entitlement.get_entitlement` — never `get_effective_limits`/`get_effective_features`, whose
free-plan fallback would be wrong for a paid-only feature.

  * entry with `subscription_active=true` (ACTIVE, TRIAL, or PAST_DUE within payment-service's grace) -> allowed;
  * no entry, or `subscription_active=false`                                                         -> 403 PLAN_REQUIRED;
  * Redis error, malformed JSON or an entry that does not validate                                    -> 503 ENTITLEMENT_UNAVAILABLE.

No extra staleness guard (owner decision): the platform's existing entitlement semantics apply unchanged.
"""

from __future__ import annotations

import uuid

from sendlo_shared.entitlement import get_entitlement
from sendlo_shared.exceptions import AppException, ForbiddenException
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.fix_entitlement")

PLAN_REQUIRED = "PLAN_REQUIRED"
ENTITLEMENT_UNAVAILABLE = "ENTITLEMENT_UNAVAILABLE"


class PlanRequiredException(ForbiddenException):
    error_code = PLAN_REQUIRED

    def __init__(self) -> None:
        msg = "AI fixes are available on paid plans. Upgrade your plan to use them."
        super().__init__(msg, errors=[{"code": PLAN_REQUIRED, "message": msg}])


class EntitlementUnavailableException(AppException):
    status_code = 503
    error_code = ENTITLEMENT_UNAVAILABLE

    def __init__(self) -> None:
        msg = "We couldn't confirm your plan right now. Please try again shortly."
        super().__init__(msg, errors=[{"code": ENTITLEMENT_UNAVAILABLE, "message": msg}])


async def require_paid_plan(redis_client, user_id: uuid.UUID) -> None:
    """Raises unless the user's cached entitlement is active. Never grants access on an error."""
    try:
        entry = await get_entitlement(redis_client, str(user_id))
    except Exception:  # noqa: BLE001 - Redis down, bad JSON, schema mismatch: all fail closed
        logger.warning("gmb_fix.entitlement_unavailable", extra={"user_id": str(user_id)})
        raise EntitlementUnavailableException() from None
    if entry is None or entry.subscription_active is not True:
        raise PlanRequiredException()
