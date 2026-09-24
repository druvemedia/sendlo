"""GMB-10D.3: persistence for `ai_image_provider_configs` (the global image
provider chain). Mirrors `AIProviderConfigRepository`: all validation lives in
`AIImageProviderConfigService`; this only reads/writes. `replace_all` is one
atomic delete-then-insert so a reader never observes a half-updated chain."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ai_image_provider_config import AIImageProviderConfig


class AIImageProviderConfigRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_all(self) -> list[AIImageProviderConfig]:
        return list(
            await self._session.scalars(
                select(AIImageProviderConfig).order_by(AIImageProviderConfig.priority.asc())
            )
        )

    async def list_enabled(self) -> list[AIImageProviderConfig]:
        return list(
            await self._session.scalars(
                select(AIImageProviderConfig)
                .where(AIImageProviderConfig.enabled.is_(True))
                .order_by(AIImageProviderConfig.priority.asc())
            )
        )

    async def replace_all(self, entries: list[dict]) -> list[AIImageProviderConfig]:
        await self._session.execute(AIImageProviderConfig.__table__.delete())
        rows = [
            AIImageProviderConfig(
                provider=e["provider"], model=e["model"], enabled=e["enabled"], priority=e["priority"]
            )
            for e in entries
        ]
        self._session.add_all(rows)
        await self._session.flush()
        return sorted(rows, key=lambda r: r.priority)
