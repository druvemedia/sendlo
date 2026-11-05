"""The account-restriction gate for notification-service's outbound side-effect points
(Sendlo V1.1, final audit §5.7; `sendlo_shared.account_restrictions`).
OFF unless ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED=true; fail-closed when on.
"""

from app.core.config import get_settings
from app.db.session import database
from app.models.account_restriction_snapshot import account_restriction_snapshot
from sendlo_shared.account_restrictions import build_gate_from_settings

restriction_gate = build_gate_from_settings(
    get_settings(), table=account_restriction_snapshot, session_factory=database.session_scope, caller="notification-service"
)
