"""The account-restriction gate for notification-service's outbound side-effect points
(Sendlo V1.1, final audit §5.7; `sendlo_shared.account_restrictions`).
OFF unless ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED=true; fail-closed when on.
"""

from app.core.config import get_settings
from app.models.account_restriction_snapshot import account_restriction_snapshot, account_restriction_worker_status
from sendlo_shared.account_restriction_workers import register_worker_reporter
from sendlo_shared.account_restrictions import build_gate_from_settings

restriction_gate = build_gate_from_settings(
    get_settings(), table=account_restriction_snapshot, caller="notification-service"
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
