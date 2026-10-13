"""Native Postgres enum types for `auth-service` models."""

from enum import StrEnum


class AvatarSource(StrEnum):
    """Where a `User.avatar_url` image currently came from — both values
    always point at a Sendlo-controlled MinIO object, never a third-party
    URL (see `AvatarService`); this only tracks provenance so a Google
    login knows whether it's safe to auto-refresh the picture.

    GOOGLE   — mirrored from the Google account's own picture at login time.
    UPLOADED — the creator uploaded their own image; a later Google login
               must never silently overwrite this.
    """

    GOOGLE = "GOOGLE"
    UPLOADED = "UPLOADED"


class IdentityProvider(StrEnum):
    """External identity providers stored in `auth.user_identities`.

    Stored as a plain string column (not a native Postgres enum) so adding
    a provider later is a code change, not an `ALTER TYPE` migration.
    Google is deliberately NOT here: Google identities live on
    `users.google_id` exactly as before and are not migrated (see
    docs/architecture/decisions/0009-external-identity-linking.md).
    """

    APPLE = "APPLE"
