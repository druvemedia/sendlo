"""Verifies `WhatsAppAccount.access_token` is actually stored encrypted in
Postgres — not just that `EncryptedString` has correct encrypt/decrypt
logic in isolation, but that the real column content in the real table is
ciphertext while the ORM transparently returns plaintext. Mirrors
gmb-service's/instagram-service's `test_encryption_at_rest.py`.
"""

import uuid

import pytest
from sqlalchemy import text

from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository

pytestmark = pytest.mark.asyncio


async def test_access_token_is_ciphertext_in_the_database(db_session):
    plaintext_access_token = "EAAG-this-is-a-fake-system-user-access-token"
    repo = WhatsAppAccountRepository(db_session)

    account = await repo.upsert_by_phone_number_id(
        user_id=uuid.uuid4(),
        waba_id=f"waba-{uuid.uuid4().hex[:8]}",
        phone_number_id=f"phone-{uuid.uuid4().hex[:8]}",
        access_token=plaintext_access_token,
        display_phone_number="+1 555-010-0000",
        verified_name="Fake Business",
    )

    raw_access_token = await db_session.scalar(
        text("SELECT access_token FROM whatsapp.whatsapp_accounts WHERE id = :id"), {"id": account.id}
    )

    assert raw_access_token != plaintext_access_token
    assert plaintext_access_token not in raw_access_token

    reloaded = await repo.get_by_id(account.id)
    assert reloaded.access_token == plaintext_access_token
