"""Persistence for `GmbAutomationSettings` — one row per location."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.automation_settings import GmbAutomationSettings
from app.models.enums import AutomationStatus


class AutomationSettingsRepository:
    """CRUD access to the `gmb.gmb_automation_settings` table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_location_id(self, gmb_location_id: uuid.UUID) -> GmbAutomationSettings | None:
        stmt = select(GmbAutomationSettings).where(GmbAutomationSettings.gmb_location_id == gmb_location_id)
        return await self._session.scalar(stmt)

    async def get_or_create_default(self, gmb_location_id: uuid.UUID) -> GmbAutomationSettings:
        """Every location has effective automation settings even before the
        business ever opens the settings screen — the product default
        (3-5 AUTO / 1-2 FLAG, automation enabled) applies from the moment a
        location is enabled, not just after an explicit PUT.
        """
        settings = await self.get_by_location_id(gmb_location_id)
        if settings is None:
            settings = GmbAutomationSettings(gmb_location_id=gmb_location_id)
            self._session.add(settings)
            await self._session.flush()
        return settings

    async def update(
        self,
        gmb_location_id: uuid.UUID,
        *,
        status: AutomationStatus,
        auto_reply_min_rating: int,
        auto_reply_max_rating: int,
        reply_mode: str,
    ) -> GmbAutomationSettings:
        """`reply_mode` (GMB-9D) is computed by the SERVICE, from `status`
        and the row's own current value — see
        `AutomationSettingsService._reply_mode_after_status_update`'s own
        docstring for why this method never derives it itself (never
        `AUTO_4_5`: this is the generic PUT path, which must never be able
        to grant it — see that function's docstring for the exact rule)."""
        settings = await self.get_or_create_default(gmb_location_id)
        settings.status = status
        settings.auto_reply_min_rating = auto_reply_min_rating
        settings.auto_reply_max_rating = auto_reply_max_rating
        settings.reply_mode = reply_mode
        await self._session.flush()
        return settings

    async def set_reply_mode(self, gmb_location_id: uuid.UUID, reply_mode: str) -> GmbAutomationSettings:
        """GMB-9D: the ONLY method `GmbReplyConsentService.grant`/`.revoke`
        ever calls — touches `reply_mode` alone, never `status` or the
        rating range, so granting/revoking consent can never silently
        change unrelated settings a caller of the generic PUT owns."""
        settings = await self.get_or_create_default(gmb_location_id)
        settings.reply_mode = reply_mode
        await self._session.flush()
        return settings

    async def set_post_mode(self, gmb_location_id: uuid.UUID, post_mode: str) -> GmbAutomationSettings:
        """GMB-12H-2: touches `post_mode` alone (never `status`, the rating
        range or `reply_mode`) — called only by `PostAutomationService` and the
        kill-switch branch of `AutomationSettingsService.update`."""
        settings = await self.get_or_create_default(gmb_location_id)
        settings.post_mode = post_mode
        await self._session.flush()
        return settings
