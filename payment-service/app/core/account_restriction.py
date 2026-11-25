"""The account-restriction gate for payment-service (H1, 2026-11-25;
`sendlo_shared.account_restrictions`). A restricted account — an open deletion
request, locked by a manual admin hard delete, or deleted within auth-service's
tombstone window — can't start a new order, mandate, renewal or plan change,
and a webhook can't activate one for it. OFF unless
ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED=true; fail-closed when on.
"""

from app.core.config import get_settings
from app.models.account_restriction_snapshot import account_restriction_snapshot
from sendlo_shared.account_restrictions import build_gate_from_settings

restriction_gate = build_gate_from_settings(
    get_settings(), table=account_restriction_snapshot, caller="payment-service"
)
