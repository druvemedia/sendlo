"""`InAppProvider` — plan §8: "not really a provider in the external
sense, just a direct DB write to `in_app_notifications`; modeled behind
the same interface for pipeline uniformity" with `EmailProvider`. Unlike
`SmtpEmailProvider` (a stateless network client, safe as a process-wide
singleton), this needs the request-scoped `InAppNotificationRepository` —
constructed per dispatch call with the current session, same lifecycle as
every other repository in this codebase, never a singleton.
"""

import uuid
from typing import Protocol

from app.models.in_app_notification import InAppNotification
from app.providers.base import ProviderResult
from app.repositories.in_app_notification_repository import InAppNotificationRepository


class InAppProvider(Protocol):
    async def send(
        self, *, user_id: uuid.UUID, notification_key: str, delivery_id: uuid.UUID, title: str, body: str,
        icon_url: str | None, action_url: str | None,
    ) -> ProviderResult: ...


class DatabaseInAppProvider:
    def __init__(self, *, in_app_repo: InAppNotificationRepository) -> None:
        self._in_app_repo = in_app_repo

    async def send(
        self, *, user_id: uuid.UUID, notification_key: str, delivery_id: uuid.UUID, title: str, body: str,
        icon_url: str | None, action_url: str | None,
    ) -> ProviderResult:
        created = await self._in_app_repo.create_if_not_duplicate(
            InAppNotification(
                user_id=user_id, notification_key=notification_key, delivery_id=delivery_id, title=title, body=body,
                icon_url=icon_url, action_url=action_url,
            )
        )
        # `created is None` means a duplicate `delivery_id` — the in-app
        # row already exists from an earlier attempt at this exact
        # delivery. That's success from the provider's perspective (the
        # notification is there, exactly once), not a failure to retry.
        return ProviderResult(success=True, provider_message_id=str(created.id) if created else None)
