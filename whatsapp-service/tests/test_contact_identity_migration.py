"""Migration c4e8b1f6d3a7 (WA5-1a) against throwaway databases with rows from before it."""

import pytest
import pytest_asyncio
from sqlalchemy.exc import DBAPIError

from tests.test_migration_bootstrap import _alembic, _run_sql, empty_database  # noqa: F401 - fixture

pytestmark = pytest.mark.asyncio
BEFORE, THIS = "a9b4d7e2c6f1", "c4e8b1f6d3a7"
_ACCOUNT = "00000000-0000-0000-0000-0000000000aa"
_ROWS = "SELECT string_agg(concat_ws('|', id, contact_wa_id, contact_name), ',' ORDER BY id) FROM whatsapp.conversations"


def _insert(number: int, **columns) -> str:
    columns = {"id": f"00000000-0000-0000-0000-{number:012d}", "user_id": _ACCOUNT, "whatsapp_account_id": _ACCOUNT, **columns}
    values = ", ".join(f"'{value}'" for value in columns.values())
    return f"INSERT INTO whatsapp.conversations ({', '.join(columns)}) VALUES ({values})"


async def _migrate(database, *args) -> str:
    result = _alembic(database, *args)
    assert result.returncode == 0, result.stderr
    return result.stdout


@pytest_asyncio.fixture
async def before(empty_database):  # noqa: F811
    """A normal conversation and one that several customers without a number were put into."""
    await _migrate(empty_database, "upgrade", BEFORE)
    await _run_sql(
        empty_database,
        "INSERT INTO whatsapp.whatsapp_accounts (id, user_id, waba_id, phone_number_id, access_token, connected)"
        f" VALUES ('{_ACCOUNT}', '{_ACCOUNT}', 'waba', 'phone', 'cipher', true)",
        _insert(1, contact_wa_id="15550001111", contact_name="Jane"),
        _insert(2, contact_wa_id=""),
    )
    return empty_database


async def test_upgrade_downgrade_and_upgrade_again_keep_every_row(before):
    rows = await _run_sql(before, _ROWS)
    for step in (("upgrade", THIS), ("downgrade", BEFORE), ("upgrade", "head")):
        await _migrate(before, *step)
        assert await _run_sql(before, _ROWS) == rows
    await _migrate(before, "check")


async def test_an_old_row_without_an_identifier_can_still_be_used_but_no_new_one_appears(before):
    await _migrate(before, "upgrade", THIS)
    await _run_sql(before, "UPDATE whatsapp.conversations SET last_read_at = now(), updated_at = now()")
    for columns in ({}, {"contact_wa_id": ""}):
        with pytest.raises(DBAPIError, match="ck_conversations_contact_identity|uq_conversations"):
            await _run_sql(before, "DELETE FROM whatsapp.conversations WHERE contact_wa_id = ''", _insert(3, **columns))
    await _run_sql(before, _insert(4, contact_user_id="US.1"), _insert(5, contact_user_id="US.2"))


async def test_the_earlier_service_version_can_still_write(before):
    await _migrate(before, "upgrade", THIS)
    await _run_sql(before, _insert(3, contact_wa_id="15550002222"))
    with pytest.raises(DBAPIError, match="uq_conversations_account_phone_only_contact"):
        await _run_sql(before, _insert(4, contact_wa_id="15550002222"))


@pytest.mark.parametrize(
    "added",
    [
        [_insert(3, contact_user_id="US.1")],
        [_insert(n, contact_user_id=f"US.{n}", contact_wa_id="15550003333") for n in (3, 4)],
    ],
    ids=["no number", "shared number"],
)
async def test_the_downgrade_refuses_instead_of_losing_a_conversation(before, added):
    await _migrate(before, "upgrade", THIS)
    await _run_sql(before, *added)
    rows = await _run_sql(before, _ROWS)

    result = _alembic(before, "downgrade", BEFORE)

    assert result.returncode != 0 and "cannot downgrade" in result.stderr
    assert await _run_sql(before, _ROWS) == rows
    assert await _run_sql(before, "SELECT version_num FROM whatsapp.alembic_version") == THIS
    assert await _run_sql(before, "SELECT count(contact_user_id) FROM whatsapp.conversations") == len(added)


async def test_the_sql_can_be_generated_for_review(empty_database):  # noqa: F811
    assert "ck_conversations_contact_identity" in await _migrate(empty_database, "upgrade", f"{BEFORE}:{THIS}", "--sql")
    assert "cannot downgrade" in await _migrate(empty_database, "downgrade", f"{THIS}:{BEFORE}", "--sql")
