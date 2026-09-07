"""AI-1: persistence for `ai_provider_configs` (the global provider chain).

All validation (unique priorities, valid providers, priority 0 present or
list empty) lives in `AIProviderConfigService`. This repo only reads/writes.
`replace_all` is used by the admin PUT: a single atomic delete-then-insert
so `ProviderRouter` never observes a half-updated chain.
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ai_provider_config import AIProviderConfig


class AIProviderConfigRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_all(self) -> list[AIProviderConfig]:
        return list(
            await self._session.scalars(
                select(AIProviderConfig).order_by(AIProviderConfig.priority.asc())
            )
        )

    async def list_enabled(self) -> list[AIProviderConfig]:
        return list(
            await self._session.scalars(
                select(AIProviderConfig)
                .where(AIProviderConfig.enabled.is_(True))
                .order_by(AIProviderConfig.priority.asc())
            )
        )

    async def replace_all(self, entries: list[dict]) -> list[AIProviderConfig]:
        """Atomic within the caller's transaction: clear the table, insert
        the new ordered set. `entries` are already validated dicts with
        `provider` / `model` / `enabled` / `priority`."""
        await self._session.execute(AIProviderConfig.__table__.delete())
        rows = [
            AIProviderConfig(
                provider=e["provider"],
                model=e["model"],
                enabled=e["enabled"],
                priority=e["priority"],
            )
            for e in entries
        ]
        self._session.add_all(rows)
        await self._session.flush()
        return sorted(rows, key=lambda r: r.priority)
