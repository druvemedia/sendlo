"""The single definition of "does this account have a usable sign-in
credential" — the `has_credential` fact `CapabilityChangedEvent` carries and
`sendlo_shared.capabilities.check_account_capability` gates on
(`PASSWORD_NOT_SET`).

Previously computed inline in three places (`AuthService`,
`AdminUserService`, `rebuild_capability_cache`) as `password_hash or
google_id`, which would have reported an Apple-only account as
credential-less. Lives in auth-service, not shared-lib: it reads
auth-service's own models, and shared-lib must not depend on any service.

Deliberately only about *credential availability*. It says nothing about
suspension, billing or permissions — those stay separate facts in the
capability chain. A linked identity provider is not evidence that the
account's email or phone has been verified.

A leftover `password_hash` is not a credential: passwords cannot be used to
sign in. An account whose only credential was one signs in with its verified
mobile number, or sets one through account recovery.
"""

from app.models.user import User
from app.repositories.user_identity_repository import UserIdentityRepository


def has_usable_credential(user: User, *, has_linked_identity: bool) -> bool:
    """Pure form, for callers that already know (e.g. batch-loaded) whether
    the user has any `user_identities` row."""
    return user.phone_verified_at is not None or user.google_id is not None or has_linked_identity


async def compute_has_credential(user: User, identities: UserIdentityRepository) -> bool:
    if user.phone_verified_at is not None or user.google_id is not None:
        return True
    return await identities.has_any_for_user(user.id)
