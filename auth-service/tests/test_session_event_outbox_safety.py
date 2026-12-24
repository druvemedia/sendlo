"""M-A Phase 2: the outbox can't be lost by a rollback, and auth-service can't run the switch without it.

- Downgrading migration b9e2d7c4a1f8 refuses while any row is left (PENDING or
  FAILED: events that were never published) and changes nothing; it drops the
  table only when it is empty, and upgrading again restores it.
- With `SESSION_REVOCATION_EVENTS_ENABLED` on, auth-service checks at start-up
  that `auth.session_event_outbox` and every column it writes exist, and refuses
  to start otherwise (logout and every other revocation would fail). Switch off:
  nothing is checked.
- Every session revocation runs in the API process, the one that runs that check.

The migration is run with Alembic's real operations inside a transaction that is
always rolled back, so the shared test database is never changed.
"""

import ast
import asyncio
import importlib.util
import pathlib
import uuid

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from sqlalchemy import exc as sa_exc
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

import app.main as main
from app.core.config import get_settings
from app.services.session_revocation_events import SessionEventOutboxMissingError, verify_session_event_outbox

settings = get_settings()
SERVICE_ROOT = pathlib.Path(__file__).resolve().parents[1]
MIGRATION = SERVICE_ROOT / "alembic" / "versions" / "b9e2d7c4a1f8_session_event_outbox.py"


def _migration():
    spec = importlib.util.spec_from_file_location("outbox_migration_b9e2d7c4a1f8", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _in_rolled_back_transaction(steps) -> object:
    """Runs `steps(sync_connection)` in one transaction that is always rolled back; returns its result."""
    async def run():
        engine = create_async_engine(settings.database_url)
        try:
            async with engine.connect() as conn:
                transaction = await conn.begin()
                try:
                    return await conn.run_sync(steps)
                finally:
                    await transaction.rollback()
        finally:
            await engine.dispose()

    return asyncio.run(run())


def _seed(connection, statuses: list[str]) -> None:
    connection.execute(text("DELETE FROM auth.session_event_outbox"))
    for status in statuses:
        connection.execute(
            text(
                "INSERT INTO auth.session_event_outbox (id, event_id, event_name, payload, status) "
                "VALUES (:id, :event_id, 'auth.session_revoked', '{}'::jsonb, :status)"
            ),
            {"id": uuid.uuid4(), "event_id": uuid.uuid4().hex, "status": status},
        )


def _table_exists(connection) -> bool:
    return connection.execute(text("SELECT to_regclass('auth.session_event_outbox') IS NOT NULL")).scalar()


def _downgrade(connection) -> None:
    with Operations.context(MigrationContext.configure(connection)):
        _migration().downgrade()


def _upgrade(connection) -> None:
    with Operations.context(MigrationContext.configure(connection)):
        _migration().upgrade()


# --- F1: downgrade never drops an unpublished event ----------------------------------------------------------


def test_downgrade_of_an_empty_outbox_drops_it_and_upgrade_restores_it():
    def steps(connection):
        _seed(connection, [])
        _downgrade(connection)
        dropped = not _table_exists(connection)
        _upgrade(connection)  # reversible once drained
        restored = _table_exists(connection)
        _seed(connection, ["PENDING"])  # and usable again
        return dropped, restored

    assert _in_rolled_back_transaction(steps) == (True, True)


@pytest.mark.parametrize(
    ("statuses", "pending", "failed"),
    [(["PENDING"], 1, 0), (["FAILED"], 0, 1), (["PENDING", "PENDING", "FAILED"], 2, 1)],
    ids=["pending", "failed", "both"],
)
def test_downgrade_refuses_while_any_event_is_left_and_drops_nothing(statuses, pending, failed):
    def steps(connection):
        _seed(connection, statuses)
        connection.execute(text("SAVEPOINT before_downgrade"))
        with pytest.raises(sa_exc.DBAPIError) as refused:
            _downgrade(connection)
        connection.execute(text("ROLLBACK TO SAVEPOINT before_downgrade"))
        left = connection.execute(text("SELECT count(*) FROM auth.session_event_outbox")).scalar()
        return str(refused.value), _table_exists(connection), left

    message, still_there, left = _in_rolled_back_transaction(steps)
    assert "refusing to downgrade b9e2d7c4a1f8" in message
    assert f"still holds {pending} pending and {failed} failed" in message
    assert still_there and left == len(statuses)


def test_the_refusal_runs_before_anything_is_dropped():
    """The check is the downgrade's first statement, so even `alembic downgrade --sql` output refuses first."""
    source = MIGRATION.read_text(encoding="utf-8")
    downgrade = source[source.index("def downgrade"):]
    assert downgrade.index("REFUSE_UNLESS_EMPTY") < downgrade.index("drop_index") < downgrade.index("drop_table")


# --- F2: no traffic with the switch on and no outbox ---------------------------------------------------------


def _verify_with(prepare) -> None:
    def steps(connection):
        prepare(connection)

    async def run():
        engine = create_async_engine(settings.database_url)
        try:
            async with engine.connect() as conn:
                transaction = await conn.begin()
                try:
                    await conn.run_sync(steps)
                    await verify_session_event_outbox(conn)
                finally:
                    await transaction.rollback()
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_the_outbox_check_passes_when_the_migration_has_run():
    _verify_with(lambda connection: None)


@pytest.mark.parametrize(
    "missing",
    [
        "ALTER TABLE auth.session_event_outbox RENAME TO session_event_outbox_gone",
        "ALTER TABLE auth.session_event_outbox DROP COLUMN seq",
        "ALTER TABLE auth.session_event_outbox DROP COLUMN next_retry_at",
    ],
    ids=["no-table", "no-seq", "no-next-retry-at"],
)
def test_the_outbox_check_fails_clearly_when_the_migration_is_missing(missing):
    with pytest.raises(SessionEventOutboxMissingError) as refused:
        _verify_with(lambda connection: connection.execute(text(missing)))
    message = str(refused.value)
    assert "SESSION_REVOCATION_EVENTS_ENABLED is on" in message and "b9e2d7c4a1f8" in message
    assert "alembic upgrade head" in message and "turn the switch off" in message


def test_with_the_switch_on_and_the_migration_present_auth_service_starts(monkeypatch):
    monkeypatch.setattr(settings, "session_revocation_events_enabled", True)
    with TestClient(main.app) as client:
        assert client.get("/health").status_code in (200, 503)  # started and serving


def test_with_the_switch_on_and_no_outbox_auth_service_refuses_to_start(monkeypatch):
    monkeypatch.setattr(settings, "session_revocation_events_enabled", True)

    async def missing(connection):
        raise SessionEventOutboxMissingError("auth.session_event_outbox is missing")

    monkeypatch.setattr(main, "verify_session_event_outbox", missing)
    with pytest.raises(SessionEventOutboxMissingError):
        with TestClient(main.app):
            pass  # never reached: start-up fails before any request is accepted


def test_with_the_switch_off_nothing_is_checked(monkeypatch):
    monkeypatch.setattr(settings, "session_revocation_events_enabled", False)
    calls = []

    async def spy(connection):
        calls.append(connection)
        raise SessionEventOutboxMissingError("must not be called")

    monkeypatch.setattr(main, "verify_session_event_outbox", spy)
    with TestClient(main.app) as client:
        assert client.get("/health").status_code in (200, 503)
    assert calls == []


def test_every_session_revocation_runs_in_the_api_process_that_runs_the_check():
    """Only `app/repositories/session_repository.py` writes `revoked_at`, and no worker (another process, which
    the start-up check does not cover) calls a revoking method or builds a service that does."""
    app_dir = SERVICE_ROOT / "app"
    writers = []
    for path in app_dir.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Attribute) and node.attr == "revoked_at" and isinstance(node.ctx, ast.Store):
                writers.append(path.relative_to(app_dir).as_posix())
    assert set(writers) == {"repositories/session_repository.py"}

    revoking_calls = {"revoke", "revoke_all_for_user", "revoke_all_for_user_except"}
    revoking_imports = {"SessionRepository", "AuthService", "AdminUserService", "AccountDeletionService"}
    for path in (app_dir / "workers").glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        calls = {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
        imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
        assert not calls & revoking_calls and not imported & revoking_imports, path.name
