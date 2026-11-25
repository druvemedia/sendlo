"""`auth.deleted_user_tombstones` — H1 / H-1 (2026-11-24).

Written in the SAME transaction that physically deletes a user (the identity
step of both deletion paths), and kept only for a bounded window
(`ACCOUNT_DELETION_TOMBSTONE_MINUTES`, never shorter than the access-token
lifetime). While a tombstone is in that window the user id stays in the
account-restriction snapshot every outbound-action service mirrors.

Why: access JWTs are stateless (≤ `ACCESS_TOKEN_EXPIRE_MINUTES`). A token
issued before the account was locked stays cryptographically valid after the
identity row is gone; without this, the id would drop out of the restricted
set at the moment of deletion and that token could, for example, reconnect a
Google account to an identity that no longer exists.

Holds only the opaque user id and a DB-clock timestamp — no email, phone or
name — and is pruned once outside the window, so it is not a retained
identity record. A re-registration with the same email/phone gets a NEW user
id and is unaffected.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, func
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class DeletedUserTombstone(Base):
    __tablename__ = "deleted_user_tombstones"

    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    deleted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )
