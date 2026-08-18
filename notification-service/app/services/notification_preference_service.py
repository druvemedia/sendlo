"""Creator-facing notification-preference reads/updates (plan §6b, Gate 4).

Every method takes the authenticated `user_id` and threads it straight
into the repository's own `user_id`-scoped queries — there is no path
here that accepts a target user id from the caller, so one user can never
read or change another user's preferences (mirrors `InAppNotification
Service`'s identical ownership discipline from Gate 3).

This service only ever changes `notification_preferences` rows. It does
not — and must not — touch `notification_deliveries` or re-evaluate any
pending delivery: enforcement is the dispatch-time job of `RulesEngine
Service._is_suppressed`/`DeliveryDispatchService`, which reads this same
table fresh on every event/dispatch, so a preference change here takes
effect on the very next matching event with no restart, cache invalidation,
or second delivery path required.
"""

import uuid

from app.models.notification_preference import KNOWN_OPTIONAL_CHANNEL_KEYS, NotificationPreference
from app.repositories.notification_preference_repository import NotificationPreferenceRepository
from sendlo_shared.exceptions import ValidationException


class NotificationPreferenceService:
    def __init__(self, *, preference_repo: NotificationPreferenceRepository) -> None:
        self._preferences = preference_repo

    async def get_preferences(self, user_id: uuid.UUID) -> NotificationPreference:
        return await self._preferences.get_or_create_for_user(user_id)

    async def update_preferences(
        self, *, user_id: uuid.UUID, marketing_opt_in: bool | None, optional_channels: dict[str, bool] | None
    ) -> NotificationPreference:
        if optional_channels is not None:
            unknown = set(optional_channels) - KNOWN_OPTIONAL_CHANNEL_KEYS
            if unknown:
                raise ValidationException(f"Unknown notification channel(s): {sorted(unknown)}")

        preference = await self._preferences.get_or_create_for_user(user_id)
        if marketing_opt_in is not None:
            preference.marketing_opt_in = marketing_opt_in
        if optional_channels is not None:
            # Merge, not replace — a PATCH with `{"email": false}` must not
            # silently reset `push`/`in_app`/`sms` back to defaults.
            preference.optional_channels = {**preference.optional_channels, **optional_channels}
        return await self._preferences.save(preference)
