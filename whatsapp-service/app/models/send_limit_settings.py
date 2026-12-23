"""The admin's send limits (WA-3): at most one row. A NULL limit means "use the environment's default"."""

from sqlalchemy import CheckConstraint, Integer, SmallInteger, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin

SEND_LIMIT_SETTINGS_ID = 1


class SendLimitSettings(Base, TimestampMixin):
    __tablename__ = "send_limit_settings"

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=False)
    per_conversation_per_minute: Mapped[int | None] = mapped_column(Integer, nullable=True)
    per_user_per_minute: Mapped[int | None] = mapped_column(Integer, nullable=True)
    per_number_per_day: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_by: Mapped[str | None] = mapped_column(String(64), nullable=True)

    __table_args__ = (CheckConstraint("id = 1", name="ck_send_limit_settings_single_row"),)
