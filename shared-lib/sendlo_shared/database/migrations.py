"""Shared Alembic async-migration runner used by every service's `alembic/env.py`.

Keeps the asyncio/engine boilerplate in one place; each service's `env.py`
only supplies its own settings and model metadata. `version_table_schema` +
`include_schemas` keep each service's migration history isolated to its own
Postgres schema, even though all services share one physical database (see
`sendlo_shared.models.build_base`).

Critically, `include_schemas=True` alone makes Alembic's autogenerate
compare against *every* schema visible on the connection, not just this
service's own — so it would see the other three services' tables (from
their own migration histories) as objects to drop. `_schema_filter` (via
`include_name`) restricts autogenerate's view to exactly one schema; this is
Alembic's documented pattern for a shared-database/multiple-schema setup.
"""

from collections.abc import MutableMapping
from typing import Any

from sqlalchemy import MetaData, pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config


def _schema_filter(schema: str):
    def include_name(name: str | None, type_: str, parent_names: dict) -> bool:
        if type_ == "schema":
            return name == schema
        return True

    return include_name


def configure_offline_migrations(*, alembic_context: Any, url: str, target_metadata: MetaData, schema: str) -> None:
    """Configure Alembic for `alembic upgrade --sql` (no live DB connection)."""
    alembic_context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        version_table_schema=schema,
        include_schemas=True,
        include_name=_schema_filter(schema),
    )


async def run_async_migrations(
    *,
    alembic_context: Any,
    config_section: MutableMapping[str, Any],
    target_metadata: MetaData,
    schema: str,
) -> None:
    """Connect with an async engine and run Alembic's migration context against it."""
    connectable = async_engine_from_config(
        config_section, prefix="sqlalchemy.", poolclass=pool.NullPool, hide_parameters=True
    )

    def do_run_migrations(connection: Connection) -> None:
        alembic_context.configure(
            connection=connection,
            target_metadata=target_metadata,
            version_table_schema=schema,
            include_schemas=True,
            include_name=_schema_filter(schema),
        )
        with alembic_context.begin_transaction():
            alembic_context.run_migrations()

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()
