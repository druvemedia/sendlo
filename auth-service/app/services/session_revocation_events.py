"""M-A Phase 2: tell other services which sign-in sessions ended.

Two shapes, both switched by `SESSION_REVOCATION_EVENTS_ENABLED` (off by
default; while off, auth-service publishes exactly what it did before):

- `AuthSecurityEvent` (`PHONE_CHANGED`, `SESSIONS_REVOKED`) gains
  `kept_session_id` and `sessions_revoked` (`security_event_scope`);
- `AuthSessionRevokedEvent` (`auth.session_revoked`) for revocations that
  publish no security event: one session (logout, refresh-token reuse) or
  every session (suspension, deletion, a released unfinished sign-up).

While the switch is on, every one of these events is recorded in
`auth.session_event_outbox` in the same transaction as the revocation
(`SessionRepository.revoke*(outbox_events=...)`) and published by
`auth-session-event-publisher`, which retries until RabbitMQ accepts and routes
it. A revocation therefore never depends on RabbitMQ, and its event is never
lost to a broker outage (docs/notifications/PUSH_SESSION_VALIDATION.md).

Because the revocation itself writes the outbox row, the table must exist
before the switch is on: `verify_session_event_outbox` is run by auth-service at
start-up while the switch is on, and refuses to start without it (otherwise
every logout and revocation would fail and roll back).
"""

import uuid

from sqlalchemy import exc as sa_exc
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from app.models.session_event_outbox import SessionEventOutbox
from sendlo_shared.event_bus import AuthSecurityEvent, AuthSessionRevokedEvent

OUTBOX_MIGRATION = "b9e2d7c4a1f8"


class SessionEventOutboxMissingError(RuntimeError):
    """`SESSION_REVOCATION_EVENTS_ENABLED` is on but `auth.session_event_outbox` is missing or incomplete."""


async def verify_session_event_outbox(connection: AsyncConnection) -> None:
    """Reads no rows: selects every column the code writes, `LIMIT 0`, so a missing table or column fails here,
    at start-up, instead of in the middle of a logout. Raises `SessionEventOutboxMissingError`; any other error
    (e.g. the database being unreachable) propagates unchanged."""
    try:
        await connection.execute(select(*SessionEventOutbox.__table__.columns).limit(0))
    except sa_exc.ProgrammingError as exc:
        raise SessionEventOutboxMissingError(
            "SESSION_REVOCATION_EVENTS_ENABLED is on, but auth.session_event_outbox is missing or incomplete "
            f"(auth-service migration {OUTBOX_MIGRATION} has not run). Run the auth-service migrations "
            "(alembic upgrade head) before starting with the switch on, or turn the switch off. "
            "Refusing to start: every session revocation would fail."
        ) from exc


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


def session_revoked_events(
    *, enabled: bool, user_id: uuid.UUID, reason: str, session_id: uuid.UUID | None = None, all_sessions: bool = False
) -> list[AuthSessionRevokedEvent]:
    """The `auth.session_revoked` event to record with a revocation (`SessionRepository.revoke*(outbox_events=)`);
    none while the switch is off."""
    if not enabled:
        return []
    return [
        AuthSessionRevokedEvent(
            user_id=str(user_id),
            session_id=str(session_id) if session_id is not None else None,
            all_sessions=all_sessions,
            reason=reason,
        )
    ]


def route_security_events(*, enabled: bool, events: list[AuthSecurityEvent]) -> tuple[list, list]:
    """(recorded with the revocation, published directly afterwards). Switch on: every session-ending security
    event goes through the outbox. Switch off: published directly after the revocation, exactly as before."""
    return (list(events), []) if enabled else ([], list(events))
