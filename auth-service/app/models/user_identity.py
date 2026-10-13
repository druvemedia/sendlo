"""The `auth.user_identities` table: external identity-provider accounts
linked to a Sendlo user (Sign in with Apple today).

An identity is resolved by `(provider, provider_subject)` — the provider's
stable subject identifier — never by email. One row per (user, provider):
a Sendlo account links at most one Apple ID, and an Apple ID belongs to at
most one Sendlo account; both are enforced by unique constraints, which are
the source of truth under concurrent first sign-ins.

`users.google_id` is unchanged and not migrated here — Google identities
keep living on `users` (additive change only; see ADR 0009).

The FK to `users` is legitimate for the same reason as `sessions.user_id`:
same schema, same owning service. `ON DELETE CASCADE` means a hard-deleted
user takes its identities with it — which is why `AdminUserService.
hard_delete` revokes the Apple token *before* deleting the row.
"""

import uuid

from sqlalchemy import Boolean, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.config import get_settings
from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin
from sendlo_shared.security.encryption import EncryptedString


class UserIdentity(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "user_identities"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(f"{Base.metadata.schema}.users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    provider_subject: Mapped[str] = mapped_column(String(255), nullable=False)
    # The audience the identity token was issued for (Apple: the iOS bundle
    # ID). Needed again for the token-exchange/revocation calls, which must
    # use the same client_id the token was issued to.
    provider_client_id: Mapped[str] = mapped_column(String(255), nullable=False)
    # Email the provider reported when the identity was linked — audit only.
    # Never used to resolve an identity. May be an Apple private-relay address.
    email_at_link: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_private_email: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # Provider refresh token, Fernet-encrypted at rest — kept only so it can
    # be revoked on unlink/account deletion (Apple account-deletion guidance).
    provider_refresh_token: Mapped[str | None] = mapped_column(
        EncryptedString(get_settings().token_encryption_key), nullable=True
    )

    __table_args__ = (
        UniqueConstraint("provider", "provider_subject", name="uq_user_identities_provider_subject"),
        UniqueConstraint("user_id", "provider", name="uq_user_identities_user_provider"),
    )
