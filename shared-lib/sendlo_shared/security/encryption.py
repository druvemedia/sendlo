"""Transparent field-level encryption for sensitive columns (e.g. Meta access
tokens) at rest.

Usage in a model:

    from sendlo_shared.security.encryption import EncryptedString

    access_token: Mapped[str] = mapped_column(
        EncryptedString(get_settings().token_encryption_key), nullable=False
    )

Encryption/decryption happens transparently at the SQLAlchemy binding layer
— repositories and services keep working with plain Python `str`, only the
bytes actually written to Postgres are ciphertext. If the database is
compromised, the stored tokens alone aren't enough to call the Graph API.
"""

from cryptography.fernet import Fernet
from sqlalchemy import Text
from sqlalchemy.types import TypeDecorator


def generate_encryption_key() -> str:
    """Generate a new Fernet key, for populating a service's `.env` once.

    Not called at runtime — this is a one-off CLI-style helper
    (`python -c "from sendlo_shared.security.encryption import generate_encryption_key; print(generate_encryption_key())"`).
    """
    return Fernet.generate_key().decode("utf-8")


class EncryptedString(TypeDecorator):
    """A `Text` column that transparently encrypts on write, decrypts on read."""

    impl = Text
    cache_ok = True

    def __init__(self, key: str, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._fernet = Fernet(key.encode("utf-8") if isinstance(key, str) else key)

    def process_bind_param(self, value: str | None, dialect) -> str | None:
        if value is None:
            return None
        return self._fernet.encrypt(value.encode("utf-8")).decode("utf-8")

    def process_result_value(self, value: str | None, dialect) -> str | None:
        if value is None:
            return None
        return self._fernet.decrypt(value.encode("utf-8")).decode("utf-8")
