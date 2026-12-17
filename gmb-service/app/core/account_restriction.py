"""The account-restriction gate for gmb-service's outbound side-effect points
(Sendlo V1.1, final audit §5.7; `sendlo_shared.account_restrictions`).
OFF unless ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED=true; fail-closed when on.
"""

import uuid

from sqlalchemy import select

from app.core.config import get_settings
from app.models.account_restriction_snapshot import account_restriction_snapshot, account_restriction_worker_status
from sendlo_shared.account_restriction_workers import register_worker_reporter
from sendlo_shared.account_restrictions import (
    RestrictionState,
    AccountRestricted,
    RestrictionUnavailableException,
    RestrictionUnknown,
    build_gate_from_settings,
)
from sendlo_shared.exceptions import ForbiddenException

restriction_gate = build_gate_from_settings(
    get_settings(), table=account_restriction_snapshot, caller="gmb-service"
)


def worker_status_sessions():
    """Sessions for `account_restriction_worker_status`, from the process's ordinary pool."""
    from app.db.session import database

    return database.session_scope()


# Every worker process of this service reports its own enforcement state beside its heartbeat (audit AD-03).
register_worker_reporter(
    gate=restriction_gate, table=account_restriction_worker_status, session_factory=worker_status_sessions,
    service_version=get_settings().version,
)


class AccountRestrictedException(ForbiddenException):
    """403 `ACCOUNT_RESTRICTED`: the owner's account is restricted (an open
    deletion request, or a manual admin hard delete in progress — H1.1b), so
    nothing may be done on Google for it."""

    error_code = "ACCOUNT_RESTRICTED"

    def __init__(self) -> None:
        msg = "This account is restricted, so changes to Google can't be made."
        super().__init__(msg, errors=[{"code": "ACCOUNT_RESTRICTED", "message": msg}])


async def require_unrestricted(user_id, *, gate=None) -> None:
    """API-side fail-closed check: RESTRICTED -> 403 `ACCOUNT_RESTRICTED`;
    UNKNOWN (no fresh snapshot) -> 503 `TEMPORARILY_UNAVAILABLE`, never a
    silent ALLOW. With enforcement OFF (`ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED`
    unset) the gate answers ALLOW without any call."""
    try:
        await (gate or restriction_gate).require_allowed(user_id)
    except AccountRestricted:
        raise AccountRestrictedException() from None
    except RestrictionUnknown:
        raise RestrictionUnavailableException() from None


async def restricted_location_ids(session, restricted_user_ids: set[str]) -> set[uuid.UUID]:
    """Locations whose Google account belongs to a restricted owner."""
    if not restricted_user_ids:
        return set()
    from app.models.gmb_account import GmbAccount
    from app.models.gmb_location import GmbLocation

    rows = await session.scalars(
        select(GmbLocation.id)
        .join(GmbAccount, GmbAccount.id == GmbLocation.gmb_account_id)
        .where(GmbAccount.user_id.in_([uuid.UUID(u) for u in restricted_user_ids]))
    )
    return set(rows)


# ---------------------------------------------------------------------------------------------------------------------
# H1 / M-2 (2026-11-25): background workers
# ---------------------------------------------------------------------------------------------------------------------
async def restricted_scope(session) -> set[uuid.UUID] | None:
    """For a worker's SELECTION query: the locations of restricted owners, to EXCLUDE (so their rows never take batch
    slots from active owners), or None when restriction state is UNKNOWN — the caller then does no owner-scoped work
    this pass and claims nothing (its rows stay due and are picked up again once the state is known)."""
    restricted = await restriction_gate.restricted_set()
    if restricted is None:
        return None
    return await restricted_location_ids(session, restricted)


async def owner_state_of(session, model, row_id) -> RestrictionState:
    """The restriction state of the owner of one worker item (`model` has `gmb_location_id`, or IS `GmbLocation`),
    read fresh — used immediately before the item's Google / AI call. An item whose location or account no longer
    exists has no owner to protect; its own job logic finds nothing to act on, so it is not blocked here."""
    from app.models.gmb_account import GmbAccount
    from app.models.gmb_location import GmbLocation

    if model is GmbLocation:
        location_id = row_id
    else:
        location_id = await session.scalar(select(model.gmb_location_id).where(model.id == row_id))
    if location_id is None:
        return RestrictionState.ALLOW
    user_id = await session.scalar(
        select(GmbAccount.user_id).join(GmbLocation, GmbLocation.gmb_account_id == GmbAccount.id)
        .where(GmbLocation.id == location_id)
    )
    if user_id is None:
        return RestrictionState.ALLOW
    return await restriction_gate.state(user_id)


async def owner_allows(model, row_id, *, log_prefix: str) -> bool:
    """Per-item check for workers, in its own short session: True only when the item's owner is ALLOW. RESTRICTED or
    UNKNOWN -> False and a log line; the caller makes no Google / AI call, writes nothing for the owner, and leaves
    the item as it is (no claim taken, no attempt consumed) — a restricted owner's queued work is stopped by the
    account deletion's gmb-service step, an unknown one is retried on a later pass."""
    from app.db.session import database

    async with database.session_scope() as session:
        state = await owner_state_of(session, model, row_id)
    if state is RestrictionState.ALLOW:
        return True
    from sendlo_shared.logging import get_logger

    get_logger("gmb-service.account_restriction").info(
        f"{log_prefix}.deferred_" + ("account_restricted" if state is RestrictionState.RESTRICTED else "restriction_unknown"),
        extra={"item_id": str(row_id)},
    )
    return False
