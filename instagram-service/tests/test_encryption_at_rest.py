"""Verifies `InstagramAccount.access_token` is actually stored encrypted in
Postgres — not just that `EncryptedString` has correct encrypt/decrypt logic
in isolation, but that the real column content in the real table is
ciphertext while the ORM transparently returns plaintext.
"""

import uuid

import pytest
from sqlalchemy import text

from app.repositories.instagram_account_repository import InstagramAccountRepository

pytestmark = pytest.mark.asyncio


async def test_access_token_is_ciphertext_in_the_database(db_session):
    plaintext_token = "IGQVJ-this-is-a-fake-page-access-token-value"
    repo = InstagramAccountRepository(db_session)

    account = await repo.upsert_by_instagram_user_id(
        user_id=uuid.uuid4(),
        instagram_user_id=f"ig-{uuid.uuid4().hex[:8]}",
        facebook_page_id="page-encryption-test",
        access_token=plaintext_token,
    )

    # Bypass the ORM entirely: read the raw column value as Postgres actually
    # stored it, so `EncryptedString`'s result-processing can't mask a bug.
    raw_value = await db_session.scalar(
        text("SELECT access_token FROM instagram.instagram_accounts WHERE id = :id"),
        {"id": account.id},
    )

    assert raw_value != plaintext_token
    assert plaintext_token not in raw_value

    # The ORM layer must still transparently decrypt it.
    reloaded = await repo.get_by_id(account.id)
    assert reloaded.access_token == plaintext_token
