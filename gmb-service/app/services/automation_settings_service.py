"""Business logic for reading/writing a location's automation settings."""

import uuid

from app.models.automation_settings import GmbAutomationSettings
from app.models.enums import AutomationStatus
from app.repositories.automation_settings_repository import AutomationSettingsRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from sendlo_shared.exceptions import NotFoundException, ValidationException


class AutomationSettingsService:
    def __init__(
        self,
        *,
        location_repo: GmbLocationRepository,
        settings_repo: AutomationSettingsRepository,
    ) -> None:
        self._locations = location_repo
        self._settings = settings_repo

    async def get(self, *, user_id: uuid.UUID, location_id: uuid.UUID) -> GmbAutomationSettings:
        location = await self._locations.get_owned_by_user(location_id=location_id, user_id=user_id)
        if location is None:
            raise NotFoundException("Google Business Profile location not found")
        return await self._settings.get_or_create_default(location_id)

    async def update(
        self,
        *,
        user_id: uuid.UUID,
        location_id: uuid.UUID,
        status: AutomationStatus,
        auto_reply_min_rating: int,
        auto_reply_max_rating: int,
    ) -> GmbAutomationSettings:
        location = await self._locations.get_owned_by_user(location_id=location_id, user_id=user_id)
        if location is None:
            raise NotFoundException("Google Business Profile location not found")

        if not (1 <= auto_reply_min_rating <= 5) or not (1 <= auto_reply_max_rating <= 5):
            raise ValidationException("auto_reply_min_rating/auto_reply_max_rating must be between 1 and 5")
        if auto_reply_min_rating > auto_reply_max_rating:
            raise ValidationException("auto_reply_min_rating must be <= auto_reply_max_rating")

        return await self._settings.update(
            location_id,
            status=status,
            auto_reply_min_rating=auto_reply_min_rating,
            auto_reply_max_rating=auto_reply_max_rating,
        )
