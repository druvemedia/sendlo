"""Alembic environment for whatsapp-service.

Runs migrations against the `whatsapp` Postgres schema only (see
`sendlo_shared.database.migrations.run_async_migrations`), even though this
schema lives in the same physical database as every other service's schema.
"""

from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import get_settings
from app.models import Base
from sendlo_shared.database.migrations import configure_offline_migrations, run_async_migrations

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

settings = get_settings()
config.set_main_option("sqlalchemy.url", settings.database_url)

target_metadata = Base.metadata


async def ensure_schema() -> None:
    """Create this service's schema if it is missing.

    Alembic writes its version table into this schema before the first
    migration runs, so that migration's own CREATE SCHEMA is too late. A new
    volume gets the schema from infra/postgres/init-schemas.sql; a volume
    older than that entry does not (WA-2, audit D-1). Never drops or changes
    anything, and does not need the CREATE privilege if the schema exists.
    """
    schema = settings.postgres_schema
    engine = create_async_engine(settings.database_url, poolclass=pool.NullPool, hide_parameters=True)
    try:
        async with engine.begin() as connection:
            exists = await connection.scalar(
                text("SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname = :name"), {"name": schema}
            )
            if not exists:
                quoted = connection.dialect.identifier_preparer.quote(schema)
                await connection.execute(text(f"CREATE SCHEMA IF NOT EXISTS {quoted}"))
    finally:
        await engine.dispose()


def run_migrations_offline() -> None:
    """Emit SQL to stdout without a live DB connection (`alembic upgrade --sql`)."""
    configure_offline_migrations(
        alembic_context=context,
        url=settings.database_url,
        target_metadata=target_metadata,
        schema=settings.postgres_schema,
    )
    with context.begin_transaction():
        context.execute(f'CREATE SCHEMA IF NOT EXISTS "{settings.postgres_schema}"')
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations against a live async connection."""
    import asyncio

    async def bootstrap_and_migrate() -> None:
        await ensure_schema()
        await run_async_migrations(
            alembic_context=context,
            config_section=config.get_section(config.config_ini_section, {}),
            target_metadata=target_metadata,
            schema=settings.postgres_schema,
        )

    asyncio.run(bootstrap_and_migrate())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
