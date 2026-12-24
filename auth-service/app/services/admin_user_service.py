"""Admin-driven user lifecycle mutations — Admin Control Plane project.
Deliberately separate from `AuthService` (self-service: register/login/
change-password/etc.): these are admin-initiated actions reached only via
`app/api/v1/internal_users.py`, gated by the shared `ADMIN_SERVICE_CREDENTIAL`,
never by a creator JWT. Mirrors payment-service's `AdminPlanService` being
separate from `PlanService`, and admin-service's own `AdminManagementService`
for its own admin users.

State model (two independent-but-ordered axes on the existing `User` columns
— no new schema, per the audit finding that `is_active`/`deleted_at` already
exist and were simply never wired to an admin-facing mutation):

    ACTIVE  --suspend-->  SUSPENDED  --activate-->  ACTIVE
    ACTIVE  --delete -->  DELETED
    SUSPENDED --delete--> DELETED
    DELETED --restore-->  ACTIVE   (is_active AND deleted_at both reset)

A deleted account cannot be suspended/activated directly — it must be
restored first (`set_active` raises `ConflictException` on a deleted user).
This keeps the state machine total and unambiguous rather than allowing a
`deleted_at IS NOT NULL AND is_active = True` (or False) intermediate state
whose meaning would be a judgment call for every future reader.

Auditing: per the approved plan, admin-service owns the administrative audit
trail (its own `admin_audit_log`, recorded synchronously per request). This
service does not publish a competing audit event — it returns the mutated
`User` (before/after state is diffable by the caller) and, where a change is
also a genuine capability change (phone edited -> `phone_verified` flips),
reuses the existing `CapabilityChangedEvent` mechanism `AuthService` already
publishes for the equivalent self-service action, so consumers of that event
don't need a second signal for the same underlying fact.
"""

import uuid

from app.core.config import get_settings
from app.models.enums import DeletionRequestStatus, IdentityProvider
from app.models.user import User
from app.repositories.account_deletion_request_repository import AccountDeletionRequestRepository
from app.repositories.session_repository import SessionRepository
from app.repositories.user_identity_repository import UserIdentityRepository
from app.repositories.user_repository import UserRepository
from app.services.apple_identity_client import AppleIdentityClient
from app.services.credentials import compute_has_credential
from app.services.session_revocation_events import session_revoked_events
from sendlo_shared.event_bus import CapabilityChangedEvent, EventPublisher
from sendlo_shared.exceptions import ConflictException, NotFoundException, ValidationException
from sendlo_shared.logging import get_logger
from sendlo_shared.validators import normalize_phone, sanitize_text

logger = get_logger("auth-service.admin_user_service")


class AdminUserService:
    def __init__(
        self,
        *,
        user_repo: UserRepository,
        session_repo: SessionRepository,
        event_publisher: EventPublisher | None = None,
        identity_repo: UserIdentityRepository | None = None,
        apple_client: AppleIdentityClient | None = None,
        deletion_request_repo: AccountDeletionRequestRepository | None = None,
        avatar_storage=None,
    ) -> None:
        # Strict-deletion storage handle (`MinioObjectStorage`); None in unit
        # tests that don't exercise avatar cleanup.
        self._avatar_storage = avatar_storage
        self._users = user_repo
        self._sessions = session_repo
        self._events = event_publisher
        self._identities = identity_repo if identity_repo is not None else UserIdentityRepository(user_repo.session)
        self._apple = apple_client
        self._deletion_requests = (
            deletion_request_repo
            if deletion_request_repo is not None
            else AccountDeletionRequestRepository(user_repo.session)
        )

    async def _publish(self, event) -> None:
        if self._events is not None:
            await self._events.publish(event)

    @staticmethod
    def _all_sessions_revoked(user_id: uuid.UUID, reason: str) -> list:
        """M-A Phase 2: the `auth.session_revoked` (every session) event recorded with the revocation; none
        while `SESSION_REVOCATION_EVENTS_ENABLED` is off."""
        return session_revoked_events(
            enabled=get_settings().session_revocation_events_enabled,
            user_id=user_id, reason=reason, all_sessions=True,
        )

    async def _publish_capability_changed(self, user: User) -> None:
        await self._publish(
            CapabilityChangedEvent(
                user_id=str(user.id),
                email_verified=user.email_verified_at is not None,
                phone_verified=user.phone_verified_at is not None,
                has_credential=await compute_has_credential(user, self._identities),
            )
        )

    async def is_apple_linked(self, user_id: uuid.UUID) -> bool:
        return await self._identities.get_for_user(user_id=user_id, provider=IdentityProvider.APPLE) is not None

    async def get_user(self, user_id: uuid.UUID) -> User:
        user = await self._users.get_by_id(user_id, include_deleted=True)
        if user is None:
            raise NotFoundException("User not found")
        return user

    # ------------------------------------------------------------------
    # Profile edit — narrow allow-list (name, phone). Never email/password/
    # google_id/avatar via this path (see module docstring and
    # docs/ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md §5.2 for why email is
    # deliberately excluded for now).
    # ------------------------------------------------------------------
    async def update_profile(
        self, *, user_id: uuid.UUID, name: str | None = None, phone: str | None = None
    ) -> User:
        user = await self.get_user(user_id)

        cleaned_name: str | None = None
        if name is not None:
            cleaned_name = sanitize_text(name)
            if not cleaned_name:
                raise ValidationException("Name must not be empty", errors=[{"field": "name", "message": "required"}])

        normalized_phone: str | None = None
        if phone is not None:
            normalized_phone = normalize_phone(phone)
            existing = await self._users.get_by_phone(normalized_phone, include_deleted=True)
            if existing is not None and existing.id != user.id:
                raise ConflictException("An account with this phone number already exists")
            if (
                user.email is None
                and user.google_id is None
                and not await self._identities.has_any_for_user(user.id)
            ):
                # Any number saved here, even the same one, counts as
                # unverified: it could not sign in, and without an email the
                # account could not be recovered.
                raise ValidationException(
                    "This account's mobile number is its only way to sign in. The user must add an email first."
                )

        if cleaned_name is None and normalized_phone is None:
            raise ValidationException("No editable fields provided")

        await self._users.admin_update_profile(user, name=cleaned_name, phone=normalized_phone)
        if normalized_phone is not None:
            # A real capability change (phone_verified flips to False) —
            # same event the self-service `change_phone_verify` flow
            # publishes for the equivalent underlying fact.
            await self._publish_capability_changed(user)
        return user

    # ------------------------------------------------------------------
    # Suspend / activate
    # ------------------------------------------------------------------
    async def set_active(self, *, user_id: uuid.UUID, is_active: bool, reason: str | None = None) -> User:
        user = await self.get_user(user_id)
        if user.deleted_at is not None:
            raise ConflictException("Cannot change status of a deleted user; restore the account first")
        if user.is_active == is_active:
            raise ConflictException(f"User is already {'active' if is_active else 'suspended'}")

        await self._users.set_active(user, is_active=is_active)
        if not is_active:
            # Suspension must have a real, immediate effect on auth, not
            # just a flag: revoke every live session so no already-issued
            # refresh token can extend access, and no future refresh
            # succeeds (`AuthService.refresh` already checks `is_active`).
            # The one bounded exception — same accepted tradeoff
            # admin-service's own logout documents — is an already-issued
            # ACCESS token, which keeps validating until its own short
            # expiry (`ACCESS_TOKEN_EXPIRE_MINUTES`, 15 min by default);
            # there is no per-request DB lookup on the hot path to close
            # that window instantly, matching this codebase's existing
            # session-revocation philosophy exactly.
            await self._sessions.revoke_all_for_user(
                user.id, outbox_events=self._all_sessions_revoked(user.id, "ACCOUNT_SUSPENDED")
            )
        # Activating (un-suspending) deliberately does NOT touch sessions —
        # they were already revoked at suspend time and stay revoked; the
        # user must authenticate fresh, per the approved plan ("do not
        # automatically recreate/revive old sessions").
        return user

    # ------------------------------------------------------------------
    # Soft delete / restore
    # ------------------------------------------------------------------
    async def soft_delete(self, *, user_id: uuid.UUID, reason: str) -> User:
        if not reason or not reason.strip():
            raise ValidationException("A reason is required to delete a user", errors=[{"field": "reason", "message": "required"}])
        user = await self.get_user(user_id)
        if user.deleted_at is not None:
            raise ConflictException("User is already deleted")

        await self._users.soft_delete(user)
        await self._sessions.revoke_all_for_user(
            user.id, outbox_events=self._all_sessions_revoked(user.id, "ACCOUNT_DELETED")
        )
        return user

    async def restore(self, *, user_id: uuid.UUID) -> User:
        user = await self.get_user(user_id)
        # Sendlo V1.1 (final audit B8, §4.8 R7): `users.restore` is held by
        # ADMIN, SUPPORT and OPERATIONS — it must not revive an account whose
        # owner has an open deletion request. Enforced here, in the service
        # that owns the state, not only in admin-service.
        if await self._deletion_requests.get_open_for_user(user.id) is not None:
            raise ConflictException("User has an open account deletion request; restore is not allowed")
        # H1.1b: an account locked by a manual hard delete (no request row, so
        # the check above can't see it) is never revived mid-deletion.
        if user.deletion_requested_at is not None:
            raise ConflictException("Account deletion is in progress; restore is not allowed")
        if user.deleted_at is None:
            raise ConflictException("User is not deleted")

        await self._users.restore(user)
        # Sessions stay revoked (see `set_active`'s docstring on the same
        # principle) — restoring an account is not the same as reviving
        # whatever device sessions existed before it was deleted.
        return user

    # ------------------------------------------------------------------
    # Hard delete (Super Admin Control Plane project) — one step of
    # admin-service's cross-service deletion saga
    # (`docs/SUPER_ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md` Part C1/H5).
    # Physically removes the row. Idempotent: a repeated call for an
    # already-gone user is a safe no-op (returns cleanly), not an error —
    # required so a saga step can be safely retried after a partial
    # failure without needing to first check whether it already succeeded.
    # ------------------------------------------------------------------
    async def _refuse_before_deleting(self, user_id: uuid.UUID, *, action: str) -> None:
        """§4.8 R6/R7: while the user's deletion request is PENDING or
        APPROVED nothing irreversible may happen — the user can still
        cancel. Only DELETING (or no open request: the manual admin path)
        may proceed."""
        open_request = await self._deletion_requests.get_open_for_user(user_id)
        if open_request is not None and open_request.status != DeletionRequestStatus.DELETING.value:
            raise ConflictException(
                f"User has a {open_request.status} account deletion request; {action} is not allowed yet"
            )

    async def lock_for_deletion(self, *, user_id: uuid.UUID) -> dict:
        """H1.1b: first step of the manual hard-delete saga (admin-service
        `auth-service:deletion-lock`), run BEFORE any cleanup. Reuses the
        self-service restriction instead of a second "deleted" state: sets
        `users.deletion_requested_at` (login, refresh and every JWT-loaded
        /auth route refuse; the user enters the restricted-user snapshot every
        outbound-action service gates on) and revokes every session. Deletes
        nothing; the identity is removed only by the saga's final step.

        Idempotent: an already-locked user stays locked (sessions are revoked
        again — harmless). A user that no longer exists returns
        `user_found: false` (nothing to lock; the saga's cleanup steps are
        keyed by id and still run). A user with an open self-service request
        is refused (409): that request owns the lifecycle.

        Takes the user row lock before looking for that request, as creating
        one does (audit AD-10): of the two at the same moment exactly one
        wins, so a request can't stay cancellable once this lock is held."""
        user = await self._users.get_locked_by_id(user_id)
        if user is None:
            return {"user_found": False, "locked": False, "already_locked": False}
        open_request = await self._deletion_requests.get_open_for_user(user.id)
        if open_request is not None:
            raise ConflictException(
                f"User has a {open_request.status} account deletion request; that request owns the deletion"
            )
        already_locked = user.deletion_requested_at is not None
        if not already_locked:
            await self._users.mark_deletion_locked(user)
        # Commits the lock with the revocation (and its event).
        await self._sessions.revoke_all_for_user(
            user.id, outbox_events=self._all_sessions_revoked(user.id, "DELETION_LOCKED")
        )
        logger.info("admin.user_deletion_locked", extra={"already_locked": already_locked})
        return {"user_found": True, "locked": True, "already_locked": already_locked}

    async def purge_avatar_objects(self, *, user_id: uuid.UUID) -> dict:
        """Sendlo V1.1.3 saga step `auth-service:avatar-object`: delete every
        avatar object under `{user_id}/` (current AND orphaned earlier
        uploads) with strict deletion — raises on any storage failure, so
        the step is retried rather than reported done. Idempotent: works
        after the user row is gone (the prefix is the user id)."""
        await self._refuse_before_deleting(user_id, action="avatar deletion")
        if self._avatar_storage is None:
            raise ConflictException("Avatar storage is not configured; avatar objects cannot be verified deleted")
        deleted = await self._avatar_storage.delete_prefix_strict(prefix=f"{user_id}/")
        user = await self._users.get_by_id(user_id, include_deleted=True)
        if user is not None and user.avatar_url is not None:
            await self._users.clear_avatar(user)
        return {"avatar_objects_deleted": deleted}

    async def hard_delete(self, *, user_id: uuid.UUID) -> None:
        user = await self._users.get_by_id(user_id, include_deleted=True)
        if user is None:
            return
        # Sendlo V1.1 (§4.8 R6/R7): while the user's deletion request is
        # PENDING or APPROVED, nothing irreversible may happen — the user can
        # still cancel. Only a request that has entered DELETING (the
        # worker's point of no return) may reach this purge step.
        await self._refuse_before_deleting(user.id, action="permanent deletion")
        # Sendlo V1.1.3: avatar objects go before the row (idempotent; the
        # account-deletion saga already ran this as its own step — this also
        # covers the manual USER_HARD_DELETE path, which previously left
        # avatar files behind).
        if self._avatar_storage is not None:
            await self._avatar_storage.delete_prefix_strict(prefix=f"{user.id}/")
        # Before the row goes: `user_identities` cascades with it, taking the
        # only copy of the Apple refresh token we'd need to revoke later.
        await self._revoke_provider_tokens(user)
        await self._sessions.revoke_all_for_user(
            user.id, outbox_events=self._all_sessions_revoked(user.id, "HARD_DELETED")
        )
        # H1 / H-1: same transaction as the row deletion — the id stays in the
        # restricted set after the identity is gone, so a still-valid access
        # token issued before the lock is refused everywhere until it expires.
        await self._users.record_deletion_tombstone(user.id, keep_minutes=get_settings().effective_tombstone_minutes)
        await self._users.hard_delete(user)

    async def _revoke_provider_tokens(self, user: User) -> None:
        """Sign in with Apple: revoke Apple's grant when the account is
        permanently deleted (Apple's account-deletion guidance).

        A revocation failure raises (`AppleProviderUnavailable`, 502), which
        fails this saga step *before* anything is deleted — admin-service's
        deletion saga records the step as failed and it is retried; this
        method is idempotent, so a retry simply tries again. A successfully
        revoked token is cleared immediately, so a later retry after a
        partial failure never re-revokes it.

        Only if Apple Sign-In is not configured at all (the flag was turned
        off after identities were created) is revocation skipped — logged
        loudly rather than blocking a permanent deletion forever on a
        provider integration that no longer exists. Soft delete does NOT
        revoke: it is reversible (`restore`), and revocation is not.
        """
        for identity in await self._identities.list_for_user(user.id):
            if identity.provider != IdentityProvider.APPLE or not identity.provider_refresh_token:
                continue
            if self._apple is None or not self._apple.is_enabled:
                logger.warning(
                    "admin.apple_revocation_skipped_unconfigured", extra={"notify_user_id": str(user.id)}
                )
                continue
            await self._apple.revoke_refresh_token(
                identity.provider_refresh_token, client_id=identity.provider_client_id
            )
            await self._identities.set_refresh_token(identity, refresh_token=None)
