"""Persistence for `GmbPostAutomationConsent` (GMB-12H-2). Rows are never
deleted; business rules live in `PostAutomationService`."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.gmb_account import GmbAccount
from app.models.gmb_location import GmbLocation
from app.models.post_automation_consent import GmbPostAutomationConsent
from app.schemas.post_automation import POST_CONSENT_TEXT_VERSION


class GmbPostAutomationConsentRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_current(
        self, gmb_location_id: uuid.UUID, *, for_update: bool = False, for_share: bool = False, by_owner: bool = False
    ) -> GmbPostAutomationConsent | None:
        """The location's unrevoked consent row, if any (at most one exists).
        `for_update` (revoke) / `for_share` (the auto-approval gate) serialise a
        revocation with an in-flight system approval. `by_owner`: only if the
        CURRENT owner of the Google account granted it — what every check that
        lets the system act must pass (audit XS-01)."""
        stmt = select(GmbPostAutomationConsent).where(
            GmbPostAutomationConsent.gmb_location_id == gmb_location_id,
            GmbPostAutomationConsent.revoked_at.is_(None),
        )
        if by_owner:
            stmt = (
                stmt.join(GmbLocation, GmbLocation.id == GmbPostAutomationConsent.gmb_location_id)
                .join(GmbAccount, GmbAccount.id == GmbLocation.gmb_account_id)
                .where(GmbPostAutomationConsent.granted_by_user_id == GmbAccount.user_id)
            )
        if for_update or for_share:
            stmt = stmt.with_for_update(read=for_share and not for_update, of=GmbPostAutomationConsent)
        return await self._session.scalar(stmt.execution_options(populate_existing=True))

    async def get_active(self, gmb_location_id: uuid.UUID) -> GmbPostAutomationConsent | None:
        """The current owner's unrevoked consent, but only if it acknowledges the CURRENT text."""
        current = await self.get_current(gmb_location_id, by_owner=True)
        if current is not None and current.is_active(current_version=POST_CONSENT_TEXT_VERSION):
            return current
        return None

    async def list_for_location(self, gmb_location_id: uuid.UUID) -> list[GmbPostAutomationConsent]:
        stmt = (
            select(GmbPostAutomationConsent)
            .where(GmbPostAutomationConsent.gmb_location_id == gmb_location_id)
            .order_by(GmbPostAutomationConsent.granted_at)
        )
        return list(await self._session.scalars(stmt))

    async def create(self, **kwargs) -> GmbPostAutomationConsent:
        row = GmbPostAutomationConsent(**kwargs)
        self._session.add(row)
        await self._session.flush()
        return row

    async def save(self, row: GmbPostAutomationConsent) -> None:
        await self._session.flush()
