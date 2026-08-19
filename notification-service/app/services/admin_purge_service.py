"""One step of admin-service's cross-service user hard-delete saga (Super
Admin Control Plane project — see
`docs/SUPER_ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md` Part C1/H5, wired
into notification-service in the Notification Platform project's Gate 9).

Only genuinely user-owned rows are deleted: `notification_preferences`,
`device_tokens`, `in_app_notifications`, and `notification_deliveries`
scoped to `recipient_user_id`. Shared/global content — `notification_
templates`/`notification_template_versions`, `notification_rules` (no
`user_id` column at all; confirmed via audit, nothing to purge there), and
`notification_campaigns` themselves — is never deleted, matching the
existing established "reusable definitions vs. per-user data" retention
split already applied everywhere else in this saga (e.g. payment-service
never deletes financial records). A campaign that targeted this user keeps
existing as a campaign; only this one user's reference is stripped out of
its frozen `resolved_recipient_ids` snapshot — see `NotificationCampaign
Repository.remove_recipient_for_user`'s docstring for why that isn't a
naive list removal.

Ordering is FK-driven, not arbitrary: `in_app_notifications.delivery_id`
and `notification_deliveries.device_token_id` are both foreign keys with
no `ondelete` clause (default RESTRICT), so a child row must be deleted
before the parent it references —
in_app_notifications -> notification_deliveries -> device_tokens.
`notification_preferences` and the campaign-reference strip have no FK
relationship to any of the above and can run in any order relative to them.

Idempotent by construction: every step is a bulk DELETE/UPDATE scoped to
`user_id`, so a repeat call for a user with nothing left to purge is a safe
0-row no-op, same guarantee every other service's purge step already makes.
The returned dict is counts only — never a credential, token, or content
field — matching Gate 8's "no secrets in admin-facing payloads" discipline.
"""

import uuid

from app.repositories.device_token_repository import DeviceTokenRepository
from app.repositories.in_app_notification_repository import InAppNotificationRepository
from app.repositories.notification_campaign_repository import NotificationCampaignRepository
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository
from app.repositories.notification_preference_repository import NotificationPreferenceRepository


class AdminPurgeService:
    def __init__(
        self,
        *,
        preference_repo: NotificationPreferenceRepository,
        device_token_repo: DeviceTokenRepository,
        in_app_repo: InAppNotificationRepository,
        delivery_repo: NotificationDeliveryRepository,
        campaign_repo: NotificationCampaignRepository,
    ) -> None:
        self._preferences = preference_repo
        self._device_tokens = device_token_repo
        self._in_app = in_app_repo
        self._deliveries = delivery_repo
        self._campaigns = campaign_repo

    async def purge_user(self, user_id: uuid.UUID) -> dict[str, int]:
        in_app_deleted = await self._in_app.delete_for_user(user_id)
        deliveries_deleted = await self._deliveries.delete_for_user(user_id)
        device_tokens_deleted = await self._device_tokens.delete_all_for_user(user_id)
        preferences_deleted = await self._preferences.delete_for_user(user_id)
        campaigns_updated = await self._campaigns.remove_recipient_for_user(user_id)

        return {
            "in_app_notifications_deleted": in_app_deleted,
            "notification_deliveries_deleted": deliveries_deleted,
            "device_tokens_deleted": device_tokens_deleted,
            "notification_preferences_deleted": preferences_deleted,
            "campaigns_recipient_reference_removed": campaigns_updated,
        }
