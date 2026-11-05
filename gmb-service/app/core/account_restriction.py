"""The account-restriction gate for gmb-service's outbound side-effect points
(Sendlo V1.1, final audit §5.7; `sendlo_shared.account_restrictions`).
OFF unless ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED=true; fail-closed when on.
"""

import uuid

from sqlalchemy import select

from app.core.config import get_settings
from app.db.session import database
from app.models.account_restriction_snapshot import account_restriction_snapshot
from sendlo_shared.account_restrictions import build_gate_from_settings

restriction_gate = build_gate_from_settings(
    get_settings(), table=account_restriction_snapshot, session_factory=database.session_scope, caller="gmb-service"
)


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
