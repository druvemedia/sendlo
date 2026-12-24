"""Alembic environment for review-service.

Runs migrations against the `review` Postgres schema only (see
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


async def _bootstrap_schema() -> None:
    """Ensure this service's Postgres schema exists BEFORE Alembic runs.

    Alembic creates its version table in `version_table_schema` (= the
    `review` schema) as the very first step of `upgrade`, *before* the
    initial migration's own `CREATE SCHEMA IF NOT EXISTS` gets a chance to
    run. On a shared cluster whose Postgres data volume predates this
    service (so `infra/postgres/init-schemas.sql` never created `review`),
    that first step fails with `InvalidSchemaNameError: schema "review"
    does not exist`.

    Creating it here first makes a fresh production bootstrap work. It is
    a plain `CREATE SCHEMA IF NOT EXISTS` — a no-op on every existing
    database and on every repeated `alembic upgrade head`, and it never
    touches another service's schema (`settings.postgres_schema` is this
    service's own, `review`).
    """
    import re

    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    schema = settings.postgres_schema
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", schema or ""):
        raise ValueError(f"refusing to bootstrap unsafe schema name: {schema!r}")

    engine = create_async_engine(settings.database_url, hide_parameters=True)
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
    finally:
        await engine.dispose()


def run_migrations_online() -> None:
    """Run migrations against a live async connection."""
    import asyncio

    async def _run() -> None:
        await _bootstrap_schema()
        await run_async_migrations(
            alembic_context=context,
            config_section=config.get_section(config.config_ini_section, {}),
            target_metadata=target_metadata,
            schema=settings.postgres_schema,
        )

    asyncio.run(_run())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
