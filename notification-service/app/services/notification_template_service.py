"""Template/version CRUD + the publish/rollback/preview/test-send
orchestration (plan §6a/§11). Version content validation
(`extract_and_validate_variables`) is the one real business rule here —
everything else is straightforward create/read composed from the two
repositories.
"""

import uuid
from datetime import datetime, timezone

from app.core.variable_allowlist import extract_and_validate_variables
from app.models.enums import Channel, DeliveryStatus, TemplateCategory, TemplateVersionStatus
from app.models.notification_delivery import NotificationDelivery
from app.models.notification_template import NotificationTemplate
from app.models.notification_template_version import NotificationTemplateVersion
from app.providers.base import EmailProvider
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository
from app.repositories.notification_template_repository import NotificationTemplateRepository
from app.repositories.notification_template_version_repository import NotificationTemplateVersionRepository
from app.services.email_renderer import render_email
from app.services.in_app_renderer import render_in_app
from app.services.push_renderer import render_push
from sendlo_shared.exceptions import ConflictException, NotFoundException, ValidationException


def _collect_all_strings(value: object) -> list[str]:
    """Every string leaf in an arbitrary JSON-like `content` blob — used to
    extract `{{token}}` references regardless of block type, so a new
    block type never needs a matching update here."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _collect_all_strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _collect_all_strings(v)]
    return []


class NotificationTemplateService:
    def __init__(
        self,
        *,
        template_repo: NotificationTemplateRepository,
        version_repo: NotificationTemplateVersionRepository,
        delivery_repo: NotificationDeliveryRepository,
        email_provider: EmailProvider,
    ) -> None:
        self._templates = template_repo
        self._versions = version_repo
        self._deliveries = delivery_repo
        self._email_provider = email_provider

    async def create_template(
        self,
        *,
        notification_key: str,
        channel: Channel,
        name: str,
        category: TemplateCategory,
        preference_tier,
        is_system: bool = False,
    ) -> NotificationTemplate:
        existing = await self._templates.get_by_key_channel(notification_key=notification_key, channel=channel)
        if existing is not None:
            raise ConflictException(
                f"A template already exists for notification_key={notification_key!r}, channel={channel.value!r}"
            )
        return await self._templates.create(
            NotificationTemplate(
                notification_key=notification_key, channel=channel, name=name, category=category,
                preference_tier=preference_tier, is_system=is_system,
            )
        )

    async def get_template(self, template_id: uuid.UUID) -> NotificationTemplate:
        template = await self._templates.get_by_id(template_id)
        if template is None:
            raise NotFoundException("Template not found")
        return template

    async def list_templates(self, **kwargs) -> tuple[list[NotificationTemplate], int]:
        return await self._templates.list_page(**kwargs)

    async def list_versions(self, template_id: uuid.UUID) -> list[NotificationTemplateVersion]:
        await self.get_template(template_id)
        return await self._versions.list_for_template(template_id)

    def _validate_content(self, *, notification_key: str, channel: Channel, content: dict) -> list[str]:
        if channel == Channel.EMAIL and not isinstance(content.get("subject"), str):
            raise ValidationException("EMAIL template content requires a string 'subject'")
        if channel == Channel.IN_APP and not (
            isinstance(content.get("title"), str) and isinstance(content.get("body"), str)
        ):
            raise ValidationException("IN_APP template content requires string 'title' and 'body'")
        if channel == Channel.PUSH and not (
            isinstance(content.get("title"), str) and isinstance(content.get("body"), str)
        ):
            raise ValidationException("PUSH template content requires string 'title' and 'body'")
        text_blob = "\n".join(_collect_all_strings(content))
        return extract_and_validate_variables(notification_key=notification_key, text=text_blob)

    async def create_version(
        self, *, template_id: uuid.UUID, content: dict, created_by: uuid.UUID
    ) -> NotificationTemplateVersion:
        template = await self.get_template(template_id)
        variables_used = self._validate_content(
            notification_key=template.notification_key, channel=template.channel, content=content
        )
        version_number = await self._versions.next_version_number(template_id)
        return await self._versions.create(
            NotificationTemplateVersion(
                template_id=template_id, version_number=version_number, status=TemplateVersionStatus.DRAFT,
                content=content, variables_used=variables_used, created_by=created_by,
            )
        )

    async def get_version(self, template_id: uuid.UUID, version_id: uuid.UUID) -> NotificationTemplateVersion:
        version = await self._versions.get_by_id(version_id)
        if version is None or version.template_id != template_id:
            raise NotFoundException("Template version not found")
        return version

    async def publish_version(self, *, template_id: uuid.UUID, version_id: uuid.UUID) -> NotificationTemplateVersion:
        version = await self.get_version(template_id, version_id)
        if version.status == TemplateVersionStatus.PUBLISHED:
            return version
        currently_published = await self._versions.get_published_for_template(template_id)
        if currently_published is not None:
            currently_published.status = TemplateVersionStatus.ARCHIVED
            await self._versions.save(currently_published)
        version.status = TemplateVersionStatus.PUBLISHED
        version.published_at = datetime.now(timezone.utc)
        await self._versions.save(version)
        return version

    async def rollback_to_version(
        self, *, template_id: uuid.UUID, version_id: uuid.UUID, created_by: uuid.UUID
    ) -> NotificationTemplateVersion:
        """Rollback = a NEW version copying an old one's content, then
        published — history is never mutated (plan §5)."""
        target = await self.get_version(template_id, version_id)
        new_version = await self.create_version(template_id=template_id, content=dict(target.content), created_by=created_by)
        return await self.publish_version(template_id=template_id, version_id=new_version.id)

    async def preview(self, *, template_id: uuid.UUID, version_id: uuid.UUID | None, variables: dict) -> dict:
        template = await self.get_template(template_id)
        if version_id is not None:
            version = await self.get_version(template_id, version_id)
        else:
            version = await self._versions.get_published_for_template(template_id)
            if version is None:
                raise NotFoundException("Template has no published version to preview")

        if template.channel == Channel.EMAIL:
            subject, html_body, text_body = render_email(content=version.content, variables=variables)
            return {"channel": "EMAIL", "subject": subject, "html_body": html_body, "text_body": text_body}
        if template.channel == Channel.IN_APP:
            title, body, icon_url, action_url = render_in_app(content=version.content, variables=variables)
            return {
                "channel": "IN_APP", "title": title, "body": body, "icon_url": icon_url, "action_url": action_url,
            }
        if template.channel == Channel.PUSH:
            title, body, deep_link, image_url = render_push(content=version.content, variables=variables)
            return {
                "channel": "PUSH", "title": title, "body": body, "deep_link": deep_link, "image_url": image_url,
            }
        raise ValidationException(f"Preview not yet implemented for channel {template.channel.value!r}")

    async def test_send(
        self, *, template_id: uuid.UUID, admin_user_id: uuid.UUID, to_email: str, variables: dict
    ) -> NotificationDelivery:
        """Renders and sends SYNCHRONOUSLY — an admin testing a template
        wants immediate pass/fail feedback, not "queued, check back later."
        Still writes a `notification_deliveries` row (already in its final
        SENT/FAILED state, never PENDING) so test-sends appear in the same
        delivery log as everything else, per plan §6a/H2."""
        template = await self.get_template(template_id)
        version = await self._versions.get_published_for_template(template_id)
        if version is None:
            raise NotFoundException("Template has no published version to test-send")
        if template.channel != Channel.EMAIL:
            raise ValidationException(f"Test-send not yet implemented for channel {template.channel.value!r}")

        subject, html_body, text_body = render_email(content=version.content, variables=variables)
        result = await self._email_provider.send(to=to_email, subject=subject, html_body=html_body, text_body=text_body)

        delivery = NotificationDelivery(
            notification_key=template.notification_key, channel=template.channel,
            recipient_admin_user_id=admin_user_id, template_version_id=version.id, variables=variables,
            provider="smtp", attempts=1,
            status=DeliveryStatus.SENT if result.success else DeliveryStatus.FAILED,
            sent_at=datetime.now(timezone.utc) if result.success else None,
            failed_at=None if result.success else datetime.now(timezone.utc),
            last_error=result.error,
        )
        created = await self._deliveries.create_if_not_duplicate(delivery)
        # A test-send has no `triggering_event_id`/`campaign_id`, so the
        # partial unique indexes never apply to it — `created` is always
        # the row itself here, never `None`.
        return created
