"""Orchestrates CRUD for `MessageTemplate`, plus the one piece of real
business logic: extracting and validating `{{variable}}` tokens from
`content` at create/update time — fail fast on a typo'd variable name
rather than let a broken template sit unnoticed until something tries
(and fails) to render it, same "validate at the edge, not at use-time"
principle already applied to `Automation`'s keyword/regex validation.
"""

import re
import uuid

from sqlalchemy.orm.exc import StaleDataError

from app.core.free_tier import FREE_TIER_LIMITS
from app.models.enums import MessageTemplateType
from app.models.message_template import MessageTemplate
from app.repositories.message_template_repository import MessageTemplateRepository
from sendlo_shared.entitlement import get_effective_limits
from sendlo_shared.exceptions import ConflictException, NotFoundException, ValidationException
from sendlo_shared.redis import RedisClient
from sendlo_shared.usage import enforce_resource_limit
from sendlo_shared.validators import sanitize_text

MAX_NAME_LENGTH = 255
MAX_CONTENT_LENGTH = 4000

# Kept in sync with `TemplateRenderer`'s supported tokens on purpose — see
# that module's docstring. A template using any other `{{token}}` can never
# actually render correctly, so it's rejected here instead of silently
# storing dead text.
ALLOWED_VARIABLES = {"username", "comment", "keyword", "link", "creator_name"}
_VARIABLE_PATTERN = re.compile(r"\{\{(\w+)\}\}")


def _extract_and_validate_variables(content: str) -> list[str]:
    found = _VARIABLE_PATTERN.findall(content)
    unknown = sorted(set(found) - ALLOWED_VARIABLES)
    if unknown:
        raise ValidationException(
            f"Unknown template variable(s): {', '.join(unknown)}. "
            f"Supported: {', '.join(sorted(ALLOWED_VARIABLES))}",
            errors=[{"field": "content", "message": f"unknown_variable:{v}"} for v in unknown],
        )
    # First-occurrence order, de-duplicated — a stable, readable list for
    # the frontend to display ("this template uses: username, link").
    seen: list[str] = []
    for token in found:
        if token not in seen:
            seen.append(token)
    return seen


class MessageTemplateService:
    def __init__(self, *, template_repo: MessageTemplateRepository, redis_client: RedisClient) -> None:
        self._templates = template_repo
        self._redis = redis_client

    async def create_template(
        self,
        *,
        user_id: uuid.UUID,
        name: str,
        content: str,
        type: MessageTemplateType = MessageTemplateType.GENERIC,
    ) -> MessageTemplate:
        name = sanitize_text(name)
        if not name:
            raise ValidationException("Name must not be empty", errors=[{"field": "name", "message": "required"}])
        if len(name) > MAX_NAME_LENGTH:
            raise ValidationException(
                f"Name must be at most {MAX_NAME_LENGTH} characters",
                errors=[{"field": "name", "message": "too_long"}],
            )
        if len(content) > MAX_CONTENT_LENGTH:
            raise ValidationException(
                f"Content must be at most {MAX_CONTENT_LENGTH} characters",
                errors=[{"field": "content", "message": "too_long"}],
            )
        variables = _extract_and_validate_variables(content)

        # Usage & Limits Tracking, Phase 5: resource-count limit.
        limits = await get_effective_limits(self._redis, str(user_id), free_tier_default=FREE_TIER_LIMITS)
        current_count = await self._templates.count_for_user(user_id)
        enforce_resource_limit(
            metric="message_templates", current_count=current_count, limit=limits.get("message_templates", 0)
        )

        return await self._templates.create(
            user_id=user_id, name=name, content=content, variables=variables, type=type
        )

    async def get_template(self, *, user_id: uuid.UUID, template_id: uuid.UUID) -> MessageTemplate:
        template = await self._templates.get_by_id(template_id)
        if template is None or template.user_id != user_id:
            raise NotFoundException("Message template not found")
        return template

    async def list_templates(self, *, user_id: uuid.UUID) -> list[MessageTemplate]:
        return await self._templates.list_for_user(user_id)

    async def update_template(
        self,
        *,
        user_id: uuid.UUID,
        template_id: uuid.UUID,
        name: str | None = None,
        content: str | None = None,
        type: MessageTemplateType | None = None,
    ) -> MessageTemplate:
        template = await self.get_template(user_id=user_id, template_id=template_id)

        if name is not None:
            name = sanitize_text(name)
            if not name:
                raise ValidationException("Name must not be empty", errors=[{"field": "name", "message": "required"}])
            if len(name) > MAX_NAME_LENGTH:
                raise ValidationException(
                    f"Name must be at most {MAX_NAME_LENGTH} characters",
                    errors=[{"field": "name", "message": "too_long"}],
                )
            template.name = name

        if content is not None:
            if len(content) > MAX_CONTENT_LENGTH:
                raise ValidationException(
                    f"Content must be at most {MAX_CONTENT_LENGTH} characters",
                    errors=[{"field": "content", "message": "too_long"}],
                )
            template.content = content
            template.variables = _extract_and_validate_variables(content)

        if type is not None:
            template.type = type

        try:
            await self._templates.save(template)
        except StaleDataError as exc:
            raise ConflictException(
                "This template was modified concurrently; reload and try again"
            ) from exc
        return template

    async def delete_template(self, *, user_id: uuid.UUID, template_id: uuid.UUID) -> None:
        template = await self.get_template(user_id=user_id, template_id=template_id)
        await self._templates.soft_delete(template)
