"""M-A Phase 2: tell other services which sign-in sessions ended.

Two shapes, both switched by `SESSION_REVOCATION_EVENTS_ENABLED` (off by
default; while off, auth-service publishes exactly what it did before):

- `AuthSecurityEvent` (`PHONE_CHANGED`, `SESSIONS_REVOKED`) gains
  `kept_session_id` and `sessions_revoked` (`security_event_scope`);
- `AuthSessionRevokedEvent` (`auth.session_revoked`) for revocations that
  publish no security event: one session (logout, refresh-token reuse) or
  every session (suspension, deletion, a released unfinished sign-up).

notification-service uses them to switch off exactly the push registrations
of the ended sessions (docs/notifications/PUSH_SESSION_VALIDATION.md).
Turn the switch on only after every consumer of `auth.security_event` runs a
shared-lib with these fields and notification-service is bound to
`auth.session_revoked`.

`auth.session_revoked` is published after the revocation is committed and
best effort: a broker failure is logged (type only) and never fails or
undoes the revocation. notification-service's session check still refuses a
revoked session's registration if the event is lost.
"""

import uuid

from sendlo_shared.event_bus import AuthSessionRevokedEvent, EventPublisher
from sendlo_shared.logging import get_logger

logger = get_logger("auth-service.session_revocation_events")


def security_event_scope(
    *, enabled: bool, kept_session_id: uuid.UUID | None = None, sessions_revoked: bool = True
) -> dict:
    """Extra `AuthSecurityEvent` fields; empty while the switch is off (the old payload)."""
    if not enabled:
        return {}
    return {
        "kept_session_id": str(kept_session_id) if kept_session_id is not None else None,
        "sessions_revoked": sessions_revoked,
    }


async def publish_session_revoked(
    publisher: EventPublisher | None,
    *,
    enabled: bool,
    user_id: uuid.UUID,
    reason: str,
    session_id: uuid.UUID | None = None,
    all_sessions: bool = False,
) -> None:
    if publisher is None or not enabled:
        return
    event = AuthSessionRevokedEvent(
        user_id=str(user_id),
        session_id=str(session_id) if session_id is not None else None,
        all_sessions=all_sessions,
        reason=reason,
    )
    try:
        await publisher.publish(event)
    except Exception as exc:  # noqa: BLE001 - best effort, see module docstring
        logger.warning(
            "auth.session_revoked_publish_failed", extra={"reason": reason, "error_type": type(exc).__name__}
        )
