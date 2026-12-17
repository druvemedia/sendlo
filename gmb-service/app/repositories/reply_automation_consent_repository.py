"""Persistence for `GmbReplyAutomationConsent` (GMB-9D). Consent grant/
revoke business logic — ownership checks, the duplicate-grant rejection,
the consent-text-version check — lives in `GmbReplyConsentService`; this
repository only reads/writes rows. Rows are never deleted (see the model's
own module docstring); `revoke` sets `revoked_at`/`revoked_by_user_id` on
the existing row rather than creating or removing anything.
"""

import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.gmb_account import GmbAccount
from app.models.gmb_location import GmbLocation
from app.models.reply_automation_consent import GmbReplyAutomationConsent


class GmbReplyAutomationConsentRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_current(self, gmb_location_id: uuid.UUID) -> GmbReplyAutomationConsent | None:
        """The location's current (unrevoked) consent row, if any — at
        most one can ever exist, enforced by
        `uq_gmb_reply_automation_consents_active_per_location`. This is
        NOT the same question as "is consent active right now" (a future-
        dated `effective_from` still returns a row here) — see
        `GmbReplyAutomationConsent.is_active` for that check."""
        stmt = select(GmbReplyAutomationConsent).where(
            GmbReplyAutomationConsent.gmb_location_id == gmb_location_id,
            GmbReplyAutomationConsent.revoked_at.is_(None),
        )
        return await self._session.scalar(stmt)

    async def get_active(self, gmb_location_id: uuid.UUID, *, now: datetime) -> GmbReplyAutomationConsent | None:
        """The location's current consent, but only if it is ALSO active
        right now (see `GmbReplyAutomationConsent.is_active`) — `None`
        both when there is no current consent and when there is one but
        its `effective_from` hasn't arrived yet. The single query a future
        automation phase would use to gate an automatic action.

        Audit XS-01: also `None` unless the CURRENT owner of the Google
        account granted it, always read from the database — a consent given
        by a previous owner never authorises anything."""
        stmt = (
            select(GmbReplyAutomationConsent)
            .join(GmbLocation, GmbLocation.id == GmbReplyAutomationConsent.gmb_location_id)
            .join(GmbAccount, GmbAccount.id == GmbLocation.gmb_account_id)
            .where(
                GmbReplyAutomationConsent.gmb_location_id == gmb_location_id,
                GmbReplyAutomationConsent.revoked_at.is_(None),
                GmbReplyAutomationConsent.granted_by_user_id == GmbAccount.user_id,
            )
            .execution_options(populate_existing=True)
        )
        current = await self._session.scalar(stmt)
        if current is not None and current.is_active(now=now):
            return current
        return None

    async def create(self, **kwargs) -> GmbReplyAutomationConsent:
        row = GmbReplyAutomationConsent(**kwargs)
        self._session.add(row)
        await self._session.flush()
        return row

    async def save(self, row: GmbReplyAutomationConsent) -> None:
        await self._session.flush()
