"""Verifies `GmbAccount.access_token`/`refresh_token` are actually stored
encrypted in Postgres — not just that `EncryptedString` has correct
encrypt/decrypt logic in isolation, but that the real column content in the
real table is ciphertext while the ORM transparently returns plaintext.
Mirrors instagram-service's `test_encryption_at_rest.py`.
"""

import uuid

import pytest
from sqlalchemy import text

from app.repositories.gmb_account_repository import GmbAccountRepository

pytestmark = pytest.mark.asyncio


async def test_tokens_are_ciphertext_in_the_database(db_session):
    plaintext_access_token = "ya29.this-is-a-fake-google-access-token"
    plaintext_refresh_token = "1//this-is-a-fake-google-refresh-token"
    repo = GmbAccountRepository(db_session)

    account = await repo.upsert_by_google_user_id(
        user_id=uuid.uuid4(),
        google_user_id=f"google-{uuid.uuid4().hex[:8]}",
        access_token=plaintext_access_token,
        refresh_token=plaintext_refresh_token,
        token_expires_at=None,
        scope=None,
        email=None,
    )

    raw_access_token = await db_session.scalar(
        text("SELECT access_token FROM gmb.gmb_accounts WHERE id = :id"), {"id": account.id}
    )
    raw_refresh_token = await db_session.scalar(
        text("SELECT refresh_token FROM gmb.gmb_accounts WHERE id = :id"), {"id": account.id}
    )

    assert raw_access_token != plaintext_access_token
    assert plaintext_access_token not in raw_access_token
    assert raw_refresh_token != plaintext_refresh_token
    assert plaintext_refresh_token not in raw_refresh_token

    reloaded = await repo.get_by_id(account.id)
    assert reloaded.access_token == plaintext_access_token
    assert reloaded.refresh_token == plaintext_refresh_token
