"""Persistence for `LoginAttempt`. Pure audit-log writes/reads.

Milestone 9: widened from `email` to a generic `identifier` (+
`identifier_type`) since login now accepts either an email or a phone
number.
"""

from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.login_attempt import LoginAttempt


class LoginAttemptRepository:
    """Append-only access to the `auth.login_attempts` table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def record(
        self,
        *,
        identifier: str,
        identifier_type: str,
        success: bool,
        ip_address: str | None = None,
        reason: str | None = None,
    ) -> LoginAttempt:
        """Commits immediately rather than just flushing.

        A failed login raises `UnauthorizedException` right after this call,
        which would otherwise roll back the enclosing request's transaction
        (see `Database.get_session`) and silently discard the very audit row
        brute-force detection depends on. The attempt must survive
        independently of whether the overall request "succeeds".
        """
        attempt = LoginAttempt(
            identifier=identifier,
            identifier_type=identifier_type,
            success=success,
            ip_address=ip_address,
            reason=reason,
        )
        self._session.add(attempt)
        await self._session.commit()
        return attempt

    async def count_recent_failures(self, *, identifier: str, window: timedelta) -> int:
        """Used for brute-force detection: failed attempts for `identifier` within `window`."""
        since = datetime.now(timezone.utc) - window
        stmt = select(func.count()).select_from(LoginAttempt).where(
            LoginAttempt.identifier == identifier,
            LoginAttempt.success.is_(False),
            LoginAttempt.created_at >= since,
        )
        return (await self._session.scalar(stmt)) or 0
