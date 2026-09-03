"""Business logic for `BusinessContextVersion`.

Two write paths, two provenance layers:

  - The **owner** path (`create_owner_version` / `activate_owner_version`),
    called from the creator-JWT console, only ever touches
    `source=BUSINESS_OWNER` rows and is `user_id`-scoped.
  - The **super-admin** path (`upsert_admin_version`), called from the
    `/internal/*` route that admin-service proxies, only ever touches
    `source=SUPER_ADMIN` rows and records `created_by_admin_id`.

Precedence when both layers exist: `SUPER_ADMIN` wins. RC-1 only records
and exposes both active versions; the actual merge into a single prompt
context is RC-4's job (inside `app/services/ai/`), nowhere else.
"""

import uuid

from app.models.business_context import BusinessContextVersion
from app.models.enums import ContextSource
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.business_repository import BusinessRepository
from sendlo_shared.exceptions import ForbiddenException, NotFoundException


class BusinessContextService:
    def __init__(
        self,
        *,
        business_repo: BusinessRepository,
        context_repo: BusinessContextRepository,
    ) -> None:
        self._businesses = business_repo
        self._contexts = context_repo

    # ------------------------------------------------------------------
    # Read (console)
    # ------------------------------------------------------------------
    async def get_for_owner(
        self, *, user_id: uuid.UUID, business_id: uuid.UUID
    ) -> tuple[list[BusinessContextVersion], dict[ContextSource, BusinessContextVersion | None]]:
        await self._require_owned(user_id=user_id, business_id=business_id)
        versions = await self._contexts.list_versions(business_id)
        active = {
            ContextSource.BUSINESS_OWNER: await self._contexts.get_active(
                business_id=business_id, source=ContextSource.BUSINESS_OWNER
            ),
            ContextSource.SUPER_ADMIN: await self._contexts.get_active(
                business_id=business_id, source=ContextSource.SUPER_ADMIN
            ),
        }
        return versions, active

    # ------------------------------------------------------------------
    # Write — owner path
    # ------------------------------------------------------------------
    async def create_owner_version(
        self, *, user_id: uuid.UUID, business_id: uuid.UUID, content: dict
    ) -> BusinessContextVersion:
        await self._require_owned(user_id=user_id, business_id=business_id)
        return await self._contexts.add_active_version(
            business_id=business_id,
            source=ContextSource.BUSINESS_OWNER,
            created_by_user_id=user_id,
            created_by_admin_id=None,
            content=content,
        )

    async def activate_owner_version(
        self, *, user_id: uuid.UUID, business_id: uuid.UUID, version_id: uuid.UUID
    ) -> BusinessContextVersion:
        await self._require_owned(user_id=user_id, business_id=business_id)
        version = await self._contexts.get_version(business_id=business_id, version_id=version_id)
        if version is None:
            raise NotFoundException("Context version not found")
        if version.source is not ContextSource.BUSINESS_OWNER:
            # The console must never be able to flip the super-admin layer.
            raise ForbiddenException("Cannot activate a super-admin context version from the console")
        return await self._contexts.set_active(version)

    # ------------------------------------------------------------------
    # Write — super-admin path (admin-service proxied)
    # ------------------------------------------------------------------
    async def upsert_admin_version(
        self, *, business_id: uuid.UUID, admin_id: str, content: dict
    ) -> BusinessContextVersion:
        if await self._businesses.get_by_id(business_id) is None:
            raise NotFoundException("Business not found")
        return await self._contexts.add_active_version(
            business_id=business_id,
            source=ContextSource.SUPER_ADMIN,
            created_by_user_id=None,
            created_by_admin_id=admin_id,
            content=content,
        )

    # ------------------------------------------------------------------
    async def _require_owned(self, *, user_id: uuid.UUID, business_id: uuid.UUID) -> None:
        if await self._businesses.get_owned(user_id=user_id, business_id=business_id) is None:
            raise NotFoundException("Business not found")
