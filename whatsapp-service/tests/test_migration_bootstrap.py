"""Real `alembic` runs against throwaway databases on the test Postgres server
(WA-2, audit D-1): the migrations must work when `infra/postgres/
init-schemas.sql` never ran, and must not touch existing data."""

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import get_settings

pytestmark = pytest.mark.asyncio

SERVICE_ROOT = Path(__file__).resolve().parents[1]


async def _run_sql(url, *statements: str, autocommit: bool = False):
    engine = create_async_engine(url, poolclass=NullPool, isolation_level="AUTOCOMMIT" if autocommit else None)
    result = None
    try:
        async with engine.begin() as connection:
            for statement in statements:
                cursor = await connection.execute(text(statement))
                result = cursor.scalar() if cursor.returns_rows else None
    finally:
        await engine.dispose()
    return result


def _alembic(url, *args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "DATABASE_URL": url.render_as_string(hide_password=False)}
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args], cwd=SERVICE_ROOT, env=env, capture_output=True, text=True, timeout=120
    )


@pytest_asyncio.fixture
async def empty_database():
    """A database with no service schemas at all."""
    server = make_url(get_settings().database_url)
    name = f"wa_bootstrap_{uuid.uuid4().hex[:12]}"
    await _run_sql(server, f'CREATE DATABASE "{name}"', autocommit=True)
    try:
        yield server.set(database=name)
    finally:
        await _run_sql(server, f'DROP DATABASE "{name}" WITH (FORCE)', autocommit=True)


async def test_upgrade_works_without_the_init_script_and_matches_the_models(empty_database):
    upgrade = _alembic(empty_database, "upgrade", "head")
    assert upgrade.returncode == 0, upgrade.stderr

    check = _alembic(empty_database, "check")
    assert check.returncode == 0, check.stdout + check.stderr


async def test_repeated_upgrade_keeps_existing_rows(empty_database):
    assert _alembic(empty_database, "upgrade", "b7c4a1e8f2d9").returncode == 0
    await _run_sql(
        empty_database,
        "INSERT INTO whatsapp.whatsapp_accounts"
        " (id, user_id, waba_id, phone_number_id, access_token, connected, created_at, updated_at)"
        " VALUES (gen_random_uuid(), gen_random_uuid(), 'waba', 'phone', 'cipher', true, now(), now())",
    )

    for _ in range(2):
        upgrade = _alembic(empty_database, "upgrade", "head")
        assert upgrade.returncode == 0, upgrade.stderr

    assert await _run_sql(empty_database, "SELECT count(*) FROM whatsapp.whatsapp_accounts") == 1


async def test_existing_schema_does_not_need_the_create_privilege(empty_database):
    role = f"wa_role_{uuid.uuid4().hex[:8]}"
    await _run_sql(
        empty_database,
        f"CREATE ROLE {role} LOGIN PASSWORD 'local-test'",
        f"CREATE SCHEMA whatsapp AUTHORIZATION {role}",
    )
    try:
        # `CREATE SCHEMA IF NOT EXISTS` is refused without the CREATE privilege
        # even when the schema exists, so the check must come first.
        assert _alembic(empty_database, "upgrade", "head").returncode == 0
        await _run_sql(
            empty_database,
            f"GRANT ALL ON ALL TABLES IN SCHEMA whatsapp TO {role}",
        )
        limited = empty_database.set(username=role, password="local-test")
        upgrade = _alembic(limited, "upgrade", "head")
        assert upgrade.returncode == 0, upgrade.stderr
    finally:
        await _run_sql(empty_database, f"DROP OWNED BY {role} CASCADE", f"DROP ROLE {role}")


async def test_offline_sql_creates_the_schema_before_the_version_table(empty_database):
    result = _alembic(empty_database, "upgrade", "head", "--sql")
    assert result.returncode == 0, result.stderr
    assert result.stdout.index("CREATE SCHEMA IF NOT EXISTS") < result.stdout.index("alembic_version")
