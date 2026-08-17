"""Alembic environment for notification-service.

Runs migrations against the `notification` Postgres schema only (see
`sendlo_shared.database.migrations.run_async_migrations`), even though this
schema lives in the same physical database as every other service's schema.
"""

from logging.config import fileConfig

from alembic import context

from app.core.config import get_settings
from app.models import Base
from sendlo_shared.database.migrations import configure_offline_migrations, run_async_migrations

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

settings = get_settings()
config.set_main_option("sqlalchemy.url", settings.database_url)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Emit SQL to stdout without a live DB connection (`alembic upgrade --sql`)."""
    configure_offline_migrations(
        alembic_context=context,
        url=settings.database_url,
        target_metadata=target_metadata,
        schema=settings.postgres_schema,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations against a live async connection."""
    import asyncio

    asyncio.run(
        run_async_migrations(
            alembic_context=context,
            config_section=config.get_section(config.config_ini_section, {}),
            target_metadata=target_metadata,
            schema=settings.postgres_schema,
        )
    )


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
