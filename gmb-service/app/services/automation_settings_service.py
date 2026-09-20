"""Business logic for reading/writing a location's automation settings.

GMB-9D: this file's public methods (`get`/`update`) keep their EXACT
existing signature and return type (`GmbAutomationSettings`) — no new
required parameter, no new return shape — so every existing caller and
test is unaffected. The only change is that `update()` now also computes
`reply_mode` before writing (see `_reply_mode_after_status_update`).
Consent-table reads/writes (`GmbReplyAutomationConsent`) live entirely in
`GmbReplyConsentService`, not here — this service never touches that
table, by design (single responsibility per table).
"""

import uuid

from app.models.automation_settings import GmbAutomationSettings
from app.models.enums import AutomationStatus, GmbReplyMode
from app.repositories.automation_settings_repository import AutomationSettingsRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from sendlo_shared.exceptions import NotFoundException, ValidationException


def _reply_mode_after_status_update(*, status: AutomationStatus, current_reply_mode: str) -> str:
    """GMB-9D: what the generic `PUT /gmb/locations/{id}/automation` (the
    OLD `status` kill switch) is allowed to do to `reply_mode` — this
    function is the ENTIRE answer to "the existing PUT must no longer be a
    path to AUTO_4_5" (see `AutomationSettingsUpdateRequest`'s own
    docstring for the other half: the request schema has no `reply_mode`
    field at all, so `extra="forbid"` already rejects any attempt to pass
    one — this function never even sees a caller-supplied mode).

    Deliberately asymmetric:
      - `AUTOMATION_DISABLED` -> `DISABLED`, UNCONDITIONALLY, even
        overriding an existing `AUTO_4_5`. The kill switch is meant to be
        authoritative and fail-closed: an owner who explicitly disables
        automation must never be left with a live `AUTO_4_5` mode simply
        because they used the older, more familiar toggle instead of the
        dedicated revoke-consent endpoint. This does NOT revoke the
        underlying `GmbReplyAutomationConsent` row itself — only
        `GmbReplyConsentService.revoke` ever does that (see its own
        docstring) — so re-enabling does not silently restore `AUTO_4_5`;
        see the next branch.
      - `AUTOMATION_ENABLED` -> `APPROVAL_REQUIRED`, UNLESS the location's
        CURRENT `reply_mode` is already `AUTO_4_5`, in which case it is
        left exactly as it is. Re-affirming "still enabled" (the common
        case: a client resubmitting `status` unchanged) must never
        silently grant `AUTO_4_5` out of nothing, but must also never
        silently strip an already-active consent just because an
        unrelated field on the same row was touched — only the owner's
        own explicit revoke action may ever move a location OFF
        `AUTO_4_5` while consent is unrevoked.
    """
    if status == AutomationStatus.AUTOMATION_DISABLED:
        return GmbReplyMode.DISABLED.value
    if current_reply_mode == GmbReplyMode.AUTO_4_5.value:
        return current_reply_mode
    return GmbReplyMode.APPROVAL_REQUIRED.value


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

        current = await self._settings.get_or_create_default(location_id)
        reply_mode = _reply_mode_after_status_update(status=status, current_reply_mode=current.reply_mode)

        return await self._settings.update(
            location_id,
            status=status,
            auto_reply_min_rating=auto_reply_min_rating,
            auto_reply_max_rating=auto_reply_max_rating,
            reply_mode=reply_mode,
        )
