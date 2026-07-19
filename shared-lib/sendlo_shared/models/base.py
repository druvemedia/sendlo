"""Base declarative class and reusable mixins for all service models.

Every service defines its own tables in `app/models/`, but they all inherit
from a `Base` built here and compose these mixins so primary keys and
timestamps are consistent across the whole system.

Sendlo runs one physical PostgreSQL database shared by every service, with
each service confined to its own Postgres schema (see `postgres_schema` in
`BaseServiceSettings`). `build_base` bakes that schema into the model
metadata so every generated table is automatically qualified as
`<schema>.<table>` regardless of the connection's `search_path` — no service
can accidentally create or query a table outside its own schema.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, MetaData, func
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def build_base(schema: str) -> type[DeclarativeBase]:
    """Create a service-scoped declarative base bound to `schema`.

    Usage (in a service's `app/models/base.py`):

        from sendlo_shared.models.base import build_base

        Base = build_base("auth")
    """

    class Base(DeclarativeBase):
        metadata = MetaData(schema=schema)

    return Base


class UUIDPrimaryKeyMixin:
    """Adds a UUID v4 primary key column named `id`."""

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )


class TimestampMixin:
    """Adds `created_at` / `updated_at` columns managed by the database."""

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
