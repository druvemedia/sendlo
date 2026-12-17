"""Persistence for `AdminUser`."""

import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.admin_user import AdminUser


class AdminUserRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_id(self, admin_user_id: uuid.UUID) -> AdminUser | None:
        return await self._session.get(AdminUser, admin_user_id)

    async def get_by_email(self, email: str) -> AdminUser | None:
        stmt = select(AdminUser).where(func.lower(AdminUser.email) == email.lower())
        return await self._session.scalar(stmt)

    async def get_by_phone(self, phone: str) -> AdminUser | None:
        return await self._session.scalar(select(AdminUser).where(AdminUser.phone == phone))

    async def count_all(self) -> int:
        stmt = select(func.count()).select_from(AdminUser)
        return int(await self._session.scalar(stmt) or 0)

    async def list_page(self, *, offset: int, limit: int) -> tuple[list[AdminUser], int]:
        total = await self.count_all()
        stmt = select(AdminUser).order_by(AdminUser.created_at.desc()).offset(offset).limit(limit)
        items = list(await self._session.scalars(stmt))
        return items, total

    async def save(self, admin_user: AdminUser) -> AdminUser:
        self._session.add(admin_user)
        await self._session.flush()
        return admin_user
