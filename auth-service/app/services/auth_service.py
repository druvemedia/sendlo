"""Business logic for registration, sign-in, account recovery, email/phone
changes, session management, and login history. Routes call this; this is
where every rule (step-up, token rotation, event publishing) lives so the
API layer stays thin.

There are no passwords. The sign-in credential is a verified mobile number
plus an SMS code (Google and Apple are the alternatives), and the verified
email address is the recovery credential. `users.password_hash` still
exists in the database but nothing reads or writes it.

Unified sign-in (`phone_start` / `phone_verify`): one flow for new and
existing numbers. A new number gets an account as soon as its code is
verified; its name and email are collected afterwards, signed in. Google and
Apple work the same way. See docs/auth/UNIFIED_AUTH.md.

The older separate flows stay for released clients: `login_*`, and
`register_*`, which keeps an in-progress registration in Redis
(`RegistrationSessionStore`) until both number and email are verified.
"""

import hashlib
import hmac
import uuid
from datetime import datetime, timedelta, timezone

import jwt as pyjwt
from sqlalchemy.exc import IntegrityError
from user_agents import parse as parse_user_agent

from app.core.config import Settings
from app.models.enums import AvatarSource, IdentityProvider
from app.models.session import Session
from app.models.user import User
from app.repositories.login_attempt_repository import LoginAttemptRepository
from app.repositories.session_repository import SessionRepository, hash_operation_id, hash_refresh_token
from app.repositories.user_identity_repository import UserIdentityRepository
from app.repositories.user_repository import UserRepository
from app.schemas.auth import TokenResponse
from app.services.apple_identity_client import (
    AppleIdentity,
    AppleIdentityClient,
    InvalidAppleCredential,
)
from app.services.avatar_service import AvatarService
from app.services.credentials import compute_has_credential
from app.services.email_sender import EmailSender
from app.services.google_oauth_client import GoogleOAuthClient, GoogleProfile
from app.services.otp_service import Channel, OtpService, mask_destination
from app.services.registration_session import RegistrationSessionStore
from app.services.session_revocation_events import (
    route_security_events,
    security_event_scope,
    session_revoked_events,
)
from app.services.store_review import StoreReviewSignIn
from sendlo_shared.event_bus import (
    AuthSecurityEvent,
    CapabilityChangedEvent,
    EventPublisher,
    UserLoggedInEvent,
    UserRegisteredEvent,
)
from sendlo_shared.exceptions import (
    AppException,
    ConflictException,
    ForbiddenException,
    NotFoundException,
    UnauthorizedException,
    ValidationException,
)
from sendlo_shared.logging import get_logger
from sendlo_shared.redis import RedisClient
from sendlo_shared.redis.one_time_session import OneTimeSessionStore
from sendlo_shared.security import (
    create_access_token,
    create_refresh_token,
    decode_token,
)
from sendlo_shared.security.jwt import TokenType
from sendlo_shared.validators import normalize_email, normalize_phone, sanitize_text

logger = get_logger("auth-service.auth")

# Generic message for every credential failure — never reveal *why* a login
# failed (unknown, suspended, deleted) to avoid account enumeration.
INVALID_CREDENTIALS_MESSAGE = "Invalid credentials"
PHONE_OTP = "PHONE_OTP"

_PENDING_CHANGE_TTL_SECONDS = 600

# Shown until the user enters a name. Never empty: released clients take the
# first letter of it.
PLACEHOLDER_NAME = "Sendlo user"
# How long a number can still be moved off an account that never got further
# than verifying it (see `_release_unfinished_sign_up`).
_UNFINISHED_SIGN_UP_MAX_AGE = timedelta(hours=24)

# Sign in with Apple — stable, documented error codes (`errors[0].code`).
ACCOUNT_LINK_REQUIRED = "ACCOUNT_LINK_REQUIRED"
APPLE_EMAIL_REQUIRED = "APPLE_EMAIL_REQUIRED"
APPLE_NOT_LINKED = "APPLE_NOT_LINKED"
APPLE_ALREADY_LINKED = "APPLE_ALREADY_LINKED"
REAUTHENTICATION_REQUIRED = "REAUTHENTICATION_REQUIRED"
# Registration: the proven identifier already belongs to an account.
ACCOUNT_EXISTS = "ACCOUNT_EXISTS"
# Changing a number/email, or recovery: the proven value is someone else's.
IDENTIFIER_IN_USE = "IDENTIFIER_IN_USE"
_ACCOUNT_LINK_REQUIRED_MESSAGE = (
    "An account with this email already exists. Sign in with your existing method, "
    "then link your Apple ID from your account's security settings."
)
_APPLE_EMAIL_REQUIRED_MESSAGE = (
    "Apple did not share a verified email address, which Sendlo needs to create an account. "
    "Remove Sendlo under Apple ID > Sign in with Apple, then try again and share your email."
)


def _conflict(code: str, message: str) -> ConflictException:
    return ConflictException(message, errors=[{"code": code, "message": message}])


def _parse_device(user_agent: str | None) -> tuple[str | None, str | None]:
    """Best-effort browser/OS extraction from a raw User-Agent string."""
    if not user_agent:
        return None, None
    parsed = parse_user_agent(user_agent)
    return parsed.browser.family or None, parsed.os.family or None


class AuthService:
    def __init__(
        self,
        *,
        settings: Settings,
        user_repo: UserRepository,
        session_repo: SessionRepository,
        login_attempt_repo: LoginAttemptRepository,
        otp_service: OtpService,
        registration_sessions: RegistrationSessionStore,
        email_sender: EmailSender,
        google_oauth_client: GoogleOAuthClient,
        avatar_service: AvatarService,
        redis_client: RedisClient,
        event_publisher: EventPublisher | None = None,
        identity_repo: UserIdentityRepository | None = None,
        apple_client: AppleIdentityClient | None = None,
        store_review: StoreReviewSignIn | None = None,
    ) -> None:
        self._settings = settings
        self._store_review = store_review if store_review is not None else StoreReviewSignIn(settings, redis_client)
        self._users = user_repo
        # Defaults to the same session/transaction as `user_repo`, so user +
        # identity writes always commit or roll back together.
        self._identities = identity_repo if identity_repo is not None else UserIdentityRepository(user_repo.session)
        self._apple = apple_client
        self._sessions = session_repo
        self._login_attempts = login_attempt_repo
        self._otp = otp_service
        self._registrations = registration_sessions
        # Proof that someone controls an account's email, until they have
        # verified the number that becomes its sign-in number.
        self._recoveries = OneTimeSessionStore(
            redis_client, namespace="account_recovery", ttl_seconds=settings.recovery_session_ttl_seconds,
            error_code="RECOVERY_SESSION_INVALID", error_message="Recovery session expired. Start again",
        )
        self._email_sender = email_sender
        self._google = google_oauth_client
        self._avatars = avatar_service
        self._redis = redis_client
        self._events = event_publisher

    async def _publish(self, event) -> None:
        if self._events is not None:
            await self._events.publish(event)

    def _revocation_scope(self, *, kept_session_id: uuid.UUID | None = None, sessions_revoked: bool) -> dict:
        """M-A Phase 2: `kept_session_id`/`sessions_revoked` for a session-ending `AuthSecurityEvent`
        (nothing while `SESSION_REVOCATION_EVENTS_ENABLED` is off)."""
        return security_event_scope(
            enabled=self._settings.session_revocation_events_enabled,
            kept_session_id=kept_session_id, sessions_revoked=sessions_revoked,
        )

    def _session_revoked(
        self, user_id: uuid.UUID, *, reason: str, session_id: uuid.UUID | None = None, all_sessions: bool = False
    ) -> list:
        """M-A Phase 2: the `auth.session_revoked` event to record with the revocation (none while off)."""
        return session_revoked_events(
            enabled=self._settings.session_revocation_events_enabled, user_id=user_id,
            reason=reason, session_id=session_id, all_sessions=all_sessions,
        )

    def _route_security(self, *events: AuthSecurityEvent) -> tuple[list, list]:
        """M-A Phase 2: (recorded with the revocation, published directly after it, as before the switch)."""
        return route_security_events(enabled=self._settings.session_revocation_events_enabled, events=list(events))

    async def _notify_best_effort(self, *, to: str | None, message: str, user_id: uuid.UUID) -> None:
        """Security-notice emails must never fail the security action they're
        reporting on — logged, never raised, per the approved plan.

        Logs `notify_user_id`, not `to` — a stable, non-PII identifier is
        already available at every call site, so there's no need to put the
        recipient's email address in the log at all.

        NOT `"user_id"` — `RequestContextFilter` unconditionally overwrites
        that key with the current request's own user_id contextvar (`None`
        outside a request, e.g. in this best-effort background path) on
        every log record, silently discarding whatever gets passed here.
        Several other call sites in this file already pass `extra={"user_id":
        ...}}` and are already silently affected the same way — a pre-existing
        issue this method must not repeat, not one this change is fixing.
        """
        if not to:
            return
        try:
            await self._email_sender.send_security_notice(to=to, message=message)
        except Exception as exc:  # noqa: BLE001 - deliberately swallow: best-effort notification only
            logger.warning(
                "auth.security_notice_failed",
                extra={"notify_user_id": str(user_id), "error_type": type(exc).__name__},
            )

    async def _publish_capability_changed(self, user: User) -> None:
        """Milestone 10: the only way `capability:{user_id}` in Redis ever
        gets (re)populated — never written directly, so automation-service's
        `capability_cache_consumer` (or any future consumer) can rebuild it
        by replaying this event, without auth-service needing to know
        anything about Redis cache-key conventions belonging to other
        services.
        """
        await self._publish(
            CapabilityChangedEvent(
                user_id=str(user.id),
                email_verified=user.email_verified_at is not None,
                phone_verified=user.phone_verified_at is not None,
                has_credential=await compute_has_credential(user, self._identities),
            )
        )

    # ------------------------------------------------------------------
    # Registration (mobile number first, then email)
    # ------------------------------------------------------------------
    async def register_start(self, *, name: str, phone: str, ip_address: str | None = None) -> str:
        """Always sends a code, even to a number that already has an account:
        saying so here would let anyone test numbers. `register_verify_otp`
        says it, once the caller has proven the number is theirs."""
        normalized = normalize_phone(phone)
        await self._otp.request(channel="phone", identifier=normalized, ip_address=ip_address)
        return await self._registrations.create(name=name, primary_channel="phone", phone=normalized)

    async def register_resend_otp(
        self, *, registration_id: str, channel: Channel, ip_address: str | None = None
    ) -> None:
        session = await self._registrations.get(registration_id)
        identifier = session.get(channel)
        if identifier is None:
            raise ValidationException(f"No {channel} on this registration yet")
        await self._otp.request(channel=channel, identifier=identifier, ip_address=ip_address)

    async def register_verify_otp(self, *, registration_id: str, channel: Channel, code: str) -> str:
        """Returns the next step: "add_missing_identifier" or "complete"."""
        session = await self._registrations.get(registration_id)
        identifier = session.get(channel)
        if identifier is None:
            raise ValidationException(f"No {channel} on this registration yet")

        await self._otp.verify(channel=channel, identifier=identifier, code=code)

        # `include_deleted=True`: a soft-deleted account still holds its
        # email/phone in the unique indexes, so it counts as taken (B9).
        existing = (
            await self._users.get_by_email(identifier, include_deleted=True)
            if channel == "email"
            else await self._users.get_by_phone(identifier, include_deleted=True)
        )
        if existing is not None:
            if channel == "email":
                # Let the user continue with a different address.
                await self._registrations.update(registration_id, email=None, email_verified=False)
                raise _conflict(ACCOUNT_EXISTS, "An account with this email already exists")
            raise _conflict(ACCOUNT_EXISTS, "An account with this phone already exists")

        session = await self._registrations.update(registration_id, **{f"{channel}_verified": True})
        if session["email_verified"] and session["phone_verified"]:
            return "complete"
        return "add_missing_identifier"

    async def register_add_identifier(
        self, *, registration_id: str, email: str, ip_address: str | None = None
    ) -> None:
        session = await self._registrations.get(registration_id)
        if not session["phone_verified"]:
            raise ValidationException("Verify your mobile number first")
        if session["email_verified"]:
            raise ConflictException("This registration already has a verified email")

        normalized = normalize_email(email)
        await self._otp.request(channel="email", identifier=normalized, ip_address=ip_address)
        await self._registrations.update(registration_id, email=normalized, email_verified=False)

    async def register_complete(
        self,
        *,
        registration_id: str,
        ip_address: str | None = None,
        device_id: str | None = None,
        device_name: str | None = None,
        user_agent: str | None = None,
    ) -> TokenResponse:
        session = await self._registrations.get(registration_id)
        if not (session["email_verified"] and session["phone_verified"]):
            raise ValidationException("Verify your mobile number and email to finish signing up")

        # The duplicate checks at verify run minutes earlier; the unique
        # indexes are the real arbiter. A lost race (another registration, or
        # an account soft-deleted in between) becomes a clean 409 instead of
        # an unhandled IntegrityError → 500 (B9).
        try:
            async with self._users.savepoint():
                user = await self._users.create_verified_user(
                    name=session["name"], email=session["email"], phone=session["phone"], email_verified=True
                )
        except IntegrityError as exc:
            raise _conflict(ACCOUNT_EXISTS, "An account with this email or phone already exists") from exc
        await self._registrations.delete(registration_id)
        await self._publish(UserRegisteredEvent(user_id=str(user.id), email=user.email, phone=user.phone))
        logger.info("user.registered", extra={"user_id": str(user.id)})
        return await self._sign_in(
            user, login_method=PHONE_OTP, ip_address=ip_address,
            device_id=device_id, device_name=device_name, user_agent=user_agent,
        )

    # ------------------------------------------------------------------
    # Sign-in with a mobile number
    # ------------------------------------------------------------------
    @staticmethod
    def _may_sign_in(user: User | None) -> bool:
        """Suspended, deleted and deletion-pending accounts may not sign in
        through any path."""
        return (
            user is not None
            and user.is_active
            and user.deleted_at is None
            and user.deletion_requested_at is None
        )

    def _may_sign_in_by_phone(self, user: User | None) -> bool:
        # An unverified number (typed in by an admin) proves nothing about who
        # holds it, so it never works as a credential.
        return self._may_sign_in(user) and user.phone_verified_at is not None

    async def login_request_otp(self, *, phone: str, ip_address: str | None = None) -> None:
        """Responds identically whether or not the number can sign in; see
        `OtpService.request` for the decoy."""
        normalized = normalize_phone(phone)
        user = await self._users.get_by_phone(normalized)
        review_code = await self._store_review.code_for(normalized_phone=normalized, user=user)
        if review_code is not None:
            # The store review account: same limits, same response, nothing
            # sent. Its eligibility is checked at verify, as for everyone.
            await self._otp.request(
                channel="login_phone", identifier=normalized, ip_address=ip_address,
                deliver=False, preset_code=review_code,
            )
            return
        await self._otp.request(
            channel="login_phone", identifier=normalized, ip_address=ip_address,
            deliver=self._may_sign_in_by_phone(user), background=True,
        )

    async def login_verify_otp(
        self,
        *,
        phone: str,
        code: str,
        ip_address: str | None = None,
        device_id: str | None = None,
        device_name: str | None = None,
        user_agent: str | None = None,
    ) -> TokenResponse:
        """There is deliberately no lockout by failed sign-ins per account:
        guessing is already bounded by the attempts per code and the codes
        per day, and a lockout would let anyone block someone else's number."""
        normalized = normalize_phone(phone)
        user = await self._users.get_by_phone(normalized)
        await self._check_login_code(user, normalized, code, ip_address)
        return await self._finish_phone_sign_in(
            user, normalized, ip_address=ip_address,
            device_id=device_id, device_name=device_name, user_agent=user_agent,
        )

    async def _check_login_code(
        self, user: User | None, normalized: str, code: str, ip_address: str | None
    ) -> None:
        try:
            await self._otp.verify(channel="login_phone", identifier=normalized, code=code)
        except AppException as exc:
            reason = exc.errors[0]["code"].lower()
            await self._record_failed_login(user, normalized, ip_address, reason)
            await self._store_review.record_failure(normalized_phone=normalized, reason=reason)
            raise

    async def _finish_phone_sign_in(
        self,
        user: User | None,
        normalized: str,
        *,
        ip_address: str | None,
        device_id: str | None,
        device_name: str | None,
        user_agent: str | None,
    ) -> TokenResponse:
        """The caller has checked the code for `normalized`."""
        if not self._may_sign_in_by_phone(user):
            # Suspended, or the number moved, after the code was sent.
            await self._record_failed_login(user, normalized, ip_address, "not_allowed")
            await self._store_review.record_failure(normalized_phone=normalized, reason="not_allowed")
            raise UnauthorizedException(INVALID_CREDENTIALS_MESSAGE)

        await self._login_attempts.record(
            identifier=normalized, identifier_type="phone", success=True, ip_address=ip_address
        )
        self._store_review.record_success(normalized_phone=normalized)
        return await self._sign_in(
            user, login_method=PHONE_OTP, ip_address=ip_address,
            device_id=device_id, device_name=device_name, user_agent=user_agent,
        )

    # ------------------------------------------------------------------
    # Unified sign-in with a mobile number (new and existing accounts)
    # ------------------------------------------------------------------
    async def phone_start(self, *, phone: str, ip_address: str | None = None) -> None:
        """Always sends a code, so the answer says nothing about whether the
        number has an account. Same purpose as `login_request_otp`, so the
        limits are shared: calling both gains nothing."""
        normalized = normalize_phone(phone)
        user = await self._users.get_by_phone(normalized)
        review_code = await self._store_review.code_for(normalized_phone=normalized, user=user)
        await self._otp.request(
            channel="login_phone", identifier=normalized, ip_address=ip_address,
            deliver=review_code is None, preset_code=review_code,
        )

    async def phone_verify(
        self,
        *,
        phone: str,
        code: str,
        ip_address: str | None = None,
        device_id: str | None = None,
        device_name: str | None = None,
        user_agent: str | None = None,
    ) -> TokenResponse:
        """Sign in the account that has this number, or create one."""
        normalized = normalize_phone(phone)
        await self._check_login_code(await self._users.get_by_phone(normalized), normalized, code, ip_address)

        # From here on the caller has proven the number is theirs. A deleted
        # account still holds its number, so it is refused, not replaced.
        user = await self._users.get_by_phone(normalized, include_deleted=True)
        if user is None:
            user = await self._create_phone_user(normalized)
        if self._may_sign_in(user) and user.phone_verified_at is None:
            # Typed in by an admin, never confirmed: not proof of ownership
            # of the account. Its email is (account recovery).
            raise _conflict(
                ACCOUNT_EXISTS,
                "An account with this phone number exists but the number was never verified. Recover it by email.",
            )
        return await self._finish_phone_sign_in(
            user, normalized, ip_address=ip_address,
            device_id=device_id, device_name=device_name, user_agent=user_agent,
        )

    async def _create_phone_user(self, normalized: str) -> User:
        try:
            async with self._users.savepoint():
                user = await self._users.create_verified_user(name=PLACEHOLDER_NAME, email=None, phone=normalized)
        except IntegrityError:
            # Another request created the account meanwhile: use that one,
            # subject to the same checks as any existing account.
            return await self._users.get_by_phone(normalized, include_deleted=True)
        await self._publish(UserRegisteredEvent(user_id=str(user.id), email=None, phone=user.phone))
        logger.info("user.registered", extra={"user_id": str(user.id)})
        return user

    async def _sign_in(
        self,
        user: User,
        *,
        login_method: str,
        ip_address: str | None,
        device_id: str | None,
        device_name: str | None,
        user_agent: str | None,
    ) -> TokenResponse:
        """Issue a session and announce it. The caller has already decided
        that `user` may sign in."""
        await self._publish_capability_changed(user)
        new_session = await self._issue_new_session(
            user=user, login_method=login_method, ip_address=ip_address,
            device_id=device_id, device_name=device_name, user_agent=user_agent,
        )
        await self._publish(
            UserLoggedInEvent(
                user_id=str(user.id), session_id=new_session.session_id,
                ip_address=ip_address, auth_method=login_method,
            )
        )
        logger.info("user.logged_in", extra={"user_id": str(user.id)})
        return new_session.tokens

    # ------------------------------------------------------------------
    # Account recovery (email code, then a new sign-in number)
    # ------------------------------------------------------------------
    async def recovery_request(self, *, email: str, ip_address: str | None = None) -> None:
        """For people who cannot receive a code on their sign-in number: a
        lost number, or an account from before numbers were required."""
        normalized = normalize_email(email)
        user = await self._users.get_by_email(normalized)
        await self._otp.request(
            channel="recovery_email", identifier=normalized, ip_address=ip_address,
            deliver=self._may_recover(user), background=True,
        )

    def _may_recover(self, user: User | None) -> bool:
        return self._may_sign_in(user) and user.email_verified_at is not None

    async def recovery_verify(self, *, email: str, code: str, ip_address: str | None = None) -> str:
        """Returns the recovery token. It signs nobody in by itself."""
        normalized = normalize_email(email)
        user = await self._users.get_by_email(normalized)
        try:
            await self._otp.verify(channel="recovery_email", identifier=normalized, code=code)
        except AppException as exc:
            await self._record_failed_login(
                user, normalized, ip_address, f"recovery_{exc.errors[0]['code'].lower()}", identifier_type="email"
            )
            raise
        if not self._may_recover(user):
            raise UnauthorizedException(INVALID_CREDENTIALS_MESSAGE)
        return await self._recoveries.create({"user_id": str(user.id), "phone": None})

    async def recovery_phone_request(
        self, *, recovery_token: str, phone: str, ip_address: str | None = None
    ) -> None:
        normalized = normalize_phone(phone)
        await self._recoveries.get(recovery_token)
        await self._otp.request(channel="recovery_phone", identifier=normalized, ip_address=ip_address)
        await self._recoveries.update(recovery_token, phone=normalized)

    async def recovery_phone_verify(
        self,
        *,
        recovery_token: str,
        code: str,
        ip_address: str | None = None,
        device_id: str | None = None,
        device_name: str | None = None,
        user_agent: str | None = None,
    ) -> TokenResponse:
        recovery = await self._recoveries.get(recovery_token)
        phone = recovery["phone"]
        if phone is None:
            raise ValidationException("Enter your mobile number first")
        await self._otp.verify(channel="recovery_phone", identifier=phone, code=code)

        user = await self._users.get_by_id(uuid.UUID(recovery["user_id"]))
        if not self._may_sign_in(user):
            raise UnauthorizedException(INVALID_CREDENTIALS_MESSAGE)
        await self._claim_phone(user, phone)
        await self._recoveries.consume(recovery_token)

        # Whoever held the old number or an old session is signed out. No session is kept: the session the
        # recovering device gets is created below, after the revocation.
        scope = self._revocation_scope(sessions_revoked=True)
        recorded, direct = self._route_security(
            AuthSecurityEvent(user_id=str(user.id), action="PHONE_CHANGED", ip_address=ip_address, **scope),
            AuthSecurityEvent(user_id=str(user.id), action="SESSIONS_REVOKED", ip_address=ip_address, **scope),
        )
        await self._sessions.revoke_all_for_user(user.id, outbox_events=recorded)
        for event in direct:
            await self._publish(event)
        await self._notify_best_effort(
            to=user.email,
            message=(
                f"Your account was recovered. Its sign-in number is now {mask_destination(phone)} and all "
                "other devices were signed out. If this wasn't you, contact support immediately."
            ),
            user_id=user.id,
        )
        return await self._sign_in(
            user, login_method=PHONE_OTP, ip_address=ip_address,
            device_id=device_id, device_name=device_name, user_agent=user_agent,
        )

    async def _claim_phone(self, user: User, phone: str) -> None:
        """Make `phone`, which the caller has just verified, this account's
        number. Only reveals that a number is taken to someone who holds it."""
        message = "An account with this phone number already exists"
        owner = await self._users.get_by_phone(phone, include_deleted=True)
        held_by_other = owner is not None and owner.id != user.id
        try:
            async with self._users.savepoint():
                if held_by_other and not await self._release_unfinished_sign_up(owner.id, phone):
                    raise _conflict(IDENTIFIER_IN_USE, message)
                await self._users.update_phone(user, new_phone=phone)
        except IntegrityError as exc:
            raise _conflict(IDENTIFIER_IN_USE, message) from exc
        if held_by_other:
            # Commits, so only once the savepoint is done.
            await self._sessions.revoke_all_for_user(
                owner.id, outbox_events=self._session_revoked(owner.id, reason="SIGN_UP_RELEASED", all_sessions=True)
            )
            logger.info("auth.unfinished_sign_up_closed", extra={"closed_user_id": str(owner.id)})

    async def _release_unfinished_sign_up(self, owner_id: uuid.UUID, phone: str) -> bool:
        """Someone whose account has no number signs in by phone and gets a
        new, empty account; they then prove their old account and want the
        number on it. Allowed only while the number is the new account's sole
        credential (so whoever verified it is its owner), the account never
        got an email, and it is recent. The account is closed, not erased."""
        owner = await self._users.get_locked_by_id(owner_id)
        if (
            owner is None
            or owner.phone != phone
            or not self._may_sign_in_by_phone(owner)
            or owner.email is not None
            or owner.google_id is not None
            or await self._identities.has_any_for_user(owner.id)
            or datetime.now(timezone.utc) - owner.created_at > _UNFINISHED_SIGN_UP_MAX_AGE
        ):
            return False
        await self._users.release_phone(owner)
        await self._users.soft_delete(owner)
        return True

    def _reject_if_inactive(self, user: User) -> None:
        """Admin Control Plane project: the one shared check every
        authentication path must apply before issuing a session — a
        suspended (`is_active=False`) or soft-deleted (`deleted_at` set)
        account must never authenticate through ANY path, not just the
        mobile-number one. Same generic message as every other credential
        failure — no account-enumeration signal distinguishing "suspended"
        from "doesn't exist"."""
        if not self._may_sign_in(user):
            raise UnauthorizedException(INVALID_CREDENTIALS_MESSAGE)

    async def _record_failed_login(
        self,
        user: User | None,
        normalized: str,
        ip_address: str | None,
        reason: str,
        *,
        identifier_type: str = "phone",
    ) -> None:
        await self._login_attempts.record(
            identifier=normalized, identifier_type=identifier_type, success=False,
            ip_address=ip_address, reason=reason,
        )
        if user is not None:
            await self._publish(AuthSecurityEvent(user_id=str(user.id), action="LOGIN_FAILED", ip_address=ip_address))

    # ------------------------------------------------------------------
    # Google Sign-In
    # ------------------------------------------------------------------
    async def login_with_google(
        self,
        *,
        code: str,
        redirect_uri: str | None = None,
        code_verifier: str | None = None,
        ip_address: str | None = None,
        device_id: str | None = None,
        device_name: str | None = None,
        user_agent: str | None = None,
    ) -> TokenResponse:
        profile = await self._google.exchange_code(
            code=code, redirect_uri=redirect_uri, code_verifier=code_verifier
        )

        # Admin Control Plane project: `include_deleted=True` on both
        # lookups below is deliberate — unlike every self-service lookup
        # elsewhere in this file, Google sign-in must be able to tell "this
        # account exists but is suspended/deleted" apart from "this account
        # doesn't exist," specifically so it never falls through to the
        # `else` branch and tries to `create_verified_user` with an email
        # that's still consuming the unique index (soft-delete keeps the
        # row, and thus the email, around). See `_reject_if_inactive`.
        user = await self._users.get_by_google_id(profile.sub, include_deleted=True)
        if user is not None:
            self._reject_if_inactive(user)
        if user is None:
            normalized_email = normalize_email(profile.email)
            existing = await self._users.get_by_email(normalized_email, include_deleted=True)
            if existing is not None:
                # Security fix: auto-linking a Google identity to an existing
                # Sendlo account by email is only safe when Google itself
                # asserts that the Google account owns that email. Without
                # this, any Google identity presenting an unverified email
                # could take over the matching Sendlo account. Checked
                # first, before any check on the existing account, and
                # rejected with the same generic message as every other
                # credential failure — so the response carries no signal
                # about whether the matching account is active, suspended,
                # deleted, or unverified.
                if not profile.email_verified:
                    logger.warning("auth.google_link_rejected_unverified_email")
                    raise UnauthorizedException(INVALID_CREDENTIALS_MESSAGE)
                self._reject_if_inactive(existing)
                if existing.email_verified_at is None:
                    raise ConflictException(
                        "An account with this email already exists but is not yet verified"
                    )
                await self._users.link_google_account(existing, google_id=profile.sub)
                user = existing
                await self._publish(AuthSecurityEvent(user_id=str(user.id), action="GOOGLE_LINKED"))
                await self._notify_best_effort(
                    to=user.email,
                    message="Your Google account was linked to your Sendlo account.",
                    user_id=user.id,
                )
            else:
                user = await self._create_google_user(profile=profile, normalized_email=normalized_email)

        await self._sync_google_avatar(user, picture_url=profile.picture)
        return await self._sign_in(
            user, login_method="GOOGLE", ip_address=ip_address,
            device_id=device_id, device_name=device_name, user_agent=user_agent,
        )

    async def _create_google_user(self, *, profile: GoogleProfile, normalized_email: str) -> User:
        """First-time Google sign-in. Two concurrent first logins for the
        same Google account (a double-tapped button, a retried request)
        both pass the "not found" lookups above; the loser's insert then
        violates `ix_users_google_id`. Inside a savepoint that is recoverable:
        re-read the winner's row and log in as it, instead of a 500.
        """
        try:
            async with self._users.savepoint():
                user = await self._users.create_verified_user(
                    name=profile.name or normalized_email,
                    email=normalized_email,
                    phone=None,
                    google_id=profile.sub,
                    email_verified=profile.email_verified,
                )
        except IntegrityError:
            winner = await self._users.get_by_google_id(profile.sub, include_deleted=True)
            if winner is None:
                # The conflict was on the email, not the Google subject — a
                # different account claimed this email concurrently. Not
                # safe to guess; the client can simply retry.
                raise ConflictException("Sign-in could not be completed. Please try again.") from None
            self._reject_if_inactive(winner)
            return winner

        await self._publish(UserRegisteredEvent(user_id=str(user.id), email=user.email, phone=user.phone))
        return user

    async def _sync_google_avatar(self, user: User, *, picture_url: str | None) -> None:
        """Best-effort: a broken/unreachable Google picture must never fail
        the login it's attached to. Skips entirely if the creator has
        already uploaded their own picture — `avatar_source == UPLOADED`
        is a one-way door a Google login can never silently reopen.
        """
        if user.avatar_source == AvatarSource.UPLOADED or not picture_url:
            return
        try:
            raw_bytes = await self._avatars.fetch_google_picture(picture_url)
            new_url = await self._avatars.process_and_store(raw_bytes=raw_bytes, user_id=user.id)
        except Exception:  # noqa: BLE001 - deliberately swallow: see docstring
            logger.warning("auth.google_avatar_sync_failed", extra={"user_id": str(user.id)})
            return

        old_url = user.avatar_url
        await self._users.update_avatar(user, url=new_url, source=AvatarSource.GOOGLE)
        await self._avatars.delete_previous(old_url=old_url)

    async def unlink_google(self, *, user_id: uuid.UUID) -> None:
        user = await self.get_current_user(user_id=user_id)
        if user.phone_verified_at is None and not await self._identities.has_any_for_user(user.id):
            raise ValidationException("Verify a mobile number before unlinking your Google account")

        await self._users.unlink_google_account(user)
        await self._publish(AuthSecurityEvent(user_id=str(user.id), action="GOOGLE_UNLINKED"))
        await self._publish_capability_changed(user)
        await self._notify_best_effort(
            to=user.email,
            message="Your Google account was unlinked from your Sendlo account.",
            user_id=user.id,
        )

    # ------------------------------------------------------------------
    # Sign in with Apple
    # ------------------------------------------------------------------
    def _require_apple(self) -> AppleIdentityClient:
        """Defense in depth behind the route-level flag check: with the flag
        off, no Apple code path can authenticate anyone."""
        if self._apple is None or not self._apple.is_enabled:
            raise NotFoundException("Not Found")
        return self._apple

    async def _verify_apple_credential_once(self, *, identity_token: str, raw_nonce: str) -> AppleIdentity:
        """Full token verification, then one-time use: the SHA-256 of the
        token is claimed atomically (Redis SET NX, the same primitive as
        every other idempotency/dedup lock in this codebase) for as long as
        the token could still be accepted. A replay — the same token posted
        twice, e.g. a retried request or an intercepted one — fails even
        though its signature, audience and nonce are all still valid.
        Claimed only *after* verification, so junk tokens consume nothing.
        """
        apple = self._require_apple()
        identity = await apple.verify_identity_token(identity_token, raw_nonce=raw_nonce)
        acceptable_until = identity.issued_at + self._settings.apple_id_token_max_age_seconds
        ttl = max(1, int(acceptable_until - datetime.now(timezone.utc).timestamp()) + 60)
        token_digest = hashlib.sha256(identity_token.encode("utf-8")).hexdigest()
        if not await self._redis.acquire_idempotency_lock(f"apple-id-token:{token_digest}", ttl_seconds=ttl):
            logger.warning("apple.identity_token_replayed")
            raise InvalidAppleCredential()
        return identity

    async def login_with_apple(
        self,
        *,
        identity_token: str,
        authorization_code: str,
        raw_nonce: str,
        given_name: str | None = None,
        family_name: str | None = None,
        ip_address: str | None = None,
        device_id: str | None = None,
        device_name: str | None = None,
        user_agent: str | None = None,
    ) -> TokenResponse:
        """Returning Apple ID -> its linked account. New Apple ID -> a new
        account, but never merged into an existing one by email (409
        ACCOUNT_LINK_REQUIRED — linking is an explicit, authenticated step,
        `link_apple`). Issues the standard Sendlo session either way."""
        apple_identity = await self._verify_apple_credential_once(
            identity_token=identity_token, raw_nonce=raw_nonce
        )

        linked = await self._identities.get_by_subject(
            provider=IdentityProvider.APPLE, provider_subject=apple_identity.sub
        )
        if linked is not None:
            user = await self._users.get_by_id(linked.user_id, include_deleted=True)
            if user is None:
                raise InvalidAppleCredential()
            self._reject_if_inactive(user)
            # Returning sign-in: the name/email Apple sends (or, usually,
            # doesn't) never overwrites the account's own profile.
        else:
            user = await self._register_with_apple(
                apple_identity=apple_identity,
                authorization_code=authorization_code,
                given_name=given_name,
                family_name=family_name,
            )

        return await self._sign_in(
            user, login_method="APPLE", ip_address=ip_address,
            device_id=device_id, device_name=device_name, user_agent=user_agent,
        )

    async def _register_with_apple(
        self,
        *,
        apple_identity: AppleIdentity,
        authorization_code: str,
        given_name: str | None,
        family_name: str | None,
    ) -> User:
        # A brand-new account needs a usable email: without one we could not
        # tell that the person already has an account. Since it becomes the
        # account's verified email, only one Apple itself asserts as verified
        # counts (a private-relay address does: Apple verifies those too).
        if apple_identity.email is None or not apple_identity.email_verified:
            raise ValidationException(
                _APPLE_EMAIL_REQUIRED_MESSAGE,
                errors=[{"code": APPLE_EMAIL_REQUIRED, "message": _APPLE_EMAIL_REQUIRED_MESSAGE}],
            )
        normalized_email = normalize_email(apple_identity.email)

        existing = await self._users.get_by_email(normalized_email, include_deleted=True)
        if existing is not None:
            # Never auto-merge on email equality. Suspended/deleted accounts
            # fail exactly like every other credential failure.
            self._reject_if_inactive(existing)
            # A concurrent first sign-in with this same Apple ID may have
            # committed between `login_with_apple`'s identity lookup and this
            # email lookup. Then this account is already linked to this Apple
            # ID: use it, exactly as a returning sign-in would. Any other
            # account that merely has the email still needs explicit linking.
            linked = await self._identities.get_by_subject(
                provider=IdentityProvider.APPLE, provider_subject=apple_identity.sub
            )
            if linked is not None and linked.user_id == existing.id:
                return existing
            raise self._account_link_required()

        # Before any row exists: fail the whole sign-up if Apple can't hand
        # us a refresh token, so no Apple identity is ever stored that we
        # couldn't later revoke on unlink/account deletion.
        apple = self._require_apple()
        grant = await apple.exchange_authorization_code(authorization_code, client_id=apple_identity.audience)
        if grant.sub != apple_identity.sub:
            logger.warning("apple.code_subject_mismatch")
            await self._revoke_apple_token_quietly(grant.refresh_token, client_id=apple_identity.audience)
            raise InvalidAppleCredential()

        # The local part of a relay address is random, so it is no name.
        fallback_name = PLACEHOLDER_NAME if apple_identity.is_private_email else normalized_email.split("@", 1)[0]
        name = _apple_display_name(given_name, family_name) or fallback_name
        try:
            async with self._users.savepoint():
                user = await self._users.create_verified_user(
                    name=name,
                    email=normalized_email,
                    phone=None,
                    google_id=None,
                    email_verified=True,
                )
                await self._identities.create(
                    user_id=user.id,
                    provider=IdentityProvider.APPLE,
                    provider_subject=apple_identity.sub,
                    provider_client_id=apple_identity.audience,
                    email_at_link=normalized_email,
                    is_private_email=apple_identity.is_private_email,
                    provider_refresh_token=grant.refresh_token,
                )
        except IntegrityError:
            # Lost a concurrent first-sign-in race. Our own refresh token is
            # now an orphan (the winner stored its own) — revoke it.
            await self._revoke_apple_token_quietly(grant.refresh_token, client_id=apple_identity.audience)
            winner = await self._identities.get_by_subject(
                provider=IdentityProvider.APPLE, provider_subject=apple_identity.sub
            )
            if winner is None:
                # The collision was on the email: another account claimed it
                # concurrently. Same rule as above — never merge.
                raise self._account_link_required() from None
            user = await self._users.get_by_id(winner.user_id, include_deleted=True)
            if user is None:
                raise InvalidAppleCredential() from None
            self._reject_if_inactive(user)
            return user

        await self._publish(UserRegisteredEvent(user_id=str(user.id), email=user.email, phone=user.phone))
        logger.info("user.registered", extra={"user_id": str(user.id)})
        return user

    @staticmethod
    def _account_link_required() -> ConflictException:
        return ConflictException(
            _ACCOUNT_LINK_REQUIRED_MESSAGE,
            errors=[{"code": ACCOUNT_LINK_REQUIRED, "message": _ACCOUNT_LINK_REQUIRED_MESSAGE}],
        )

    async def _revoke_apple_token_quietly(self, refresh_token: str | None, *, client_id: str) -> None:
        """Only for tokens nothing references (a lost race / rejected grant)
        — a failure here is logged, never raised, never reported as success."""
        if not refresh_token or self._apple is None:
            return
        try:
            await self._apple.revoke_refresh_token(refresh_token, client_id=client_id)
        except Exception as exc:  # noqa: BLE001 - best-effort cleanup only
            logger.warning("apple.orphan_token_revocation_failed", extra={"error_type": type(exc).__name__})

    # ------------------------------------------------------------------
    # Step-up (confirming a sensitive action while signed in)
    # ------------------------------------------------------------------
    @staticmethod
    def _step_up_target(user: User) -> tuple[Channel, str]:
        if user.phone is not None and user.phone_verified_at is not None:
            return "stepup_phone", user.phone
        if user.email_verified_at is not None:
            return "stepup_email", user.email
        raise ForbiddenException(
            "Sign in again to continue.",
            errors=[{"code": REAUTHENTICATION_REQUIRED, "message": "A recent sign-in is required."}],
        )

    async def step_up_request(self, *, user_id: uuid.UUID, ip_address: str | None = None) -> dict[str, str]:
        user = await self.get_current_user(user_id=user_id)
        self._reject_if_inactive(user)
        channel, identifier = self._step_up_target(user)
        await self._otp.request(channel=channel, identifier=identifier, ip_address=ip_address)
        return {
            "channel": "phone" if channel == "stepup_phone" else "email",
            "destination": mask_destination(identifier),
        }

    async def _require_step_up(self, user: User, *, session_id: uuid.UUID, otp_code: str | None) -> None:
        """Required before anything that changes how the account is accessed.

        A bearer access token alone is not enough. Either the session was
        created by a real sign-in within `apple_link_reauth_max_age_seconds`
        (`sessions.created_at` is never moved by token refresh), or the caller
        presents a step-up code. Failures are 403, not 401: a 401 makes
        clients refresh and retry, which would spend a second attempt.
        """
        if otp_code is not None:
            channel, identifier = self._step_up_target(user)
            try:
                await self._otp.verify(channel=channel, identifier=identifier, code=otp_code)
            except UnauthorizedException as exc:
                raise ForbiddenException(exc.message, errors=exc.errors) from None
            return

        session_record = await self._sessions.get_by_id(session_id)
        max_age = timedelta(seconds=self._settings.apple_link_reauth_max_age_seconds)
        if (
            session_record is None
            or session_record.revoked_at is not None
            or session_record.user_id != user.id
            or datetime.now(timezone.utc) - session_record.created_at > max_age
        ):
            raise ForbiddenException(
                "Confirm it's you to continue.",
                errors=[{"code": REAUTHENTICATION_REQUIRED, "message": "A verification code is required."}],
            )

    async def link_apple(
        self,
        *,
        user_id: uuid.UUID,
        session_id: uuid.UUID,
        identity_token: str,
        authorization_code: str,
        raw_nonce: str,
        otp_code: str | None = None,
    ) -> None:
        """Explicitly attach an Apple ID to the signed-in account. Email
        equality plays no part: the Apple ID's email may differ from the
        account's, or be a private-relay address."""
        self._require_apple()
        user = await self.get_current_user(user_id=user_id)
        self._reject_if_inactive(user)
        await self._require_step_up(user, session_id=session_id, otp_code=otp_code)

        try:
            apple_identity = await self._verify_apple_credential_once(
                identity_token=identity_token, raw_nonce=raw_nonce
            )
        except InvalidAppleCredential:
            raise ForbiddenException(
                "Invalid Apple credential",
                errors=[{"code": "INVALID_APPLE_CREDENTIAL", "message": "Invalid Apple credential"}],
            ) from None

        already = await self._identities.get_by_subject(
            provider=IdentityProvider.APPLE, provider_subject=apple_identity.sub
        )
        if already is not None:
            if already.user_id == user.id:
                return  # idempotent: this exact Apple ID is already linked here
            raise self._apple_already_linked()
        if await self._identities.get_for_user(user_id=user.id, provider=IdentityProvider.APPLE) is not None:
            raise ConflictException(
                "A different Apple ID is already linked to this account. Unlink it first.",
                errors=[{"code": APPLE_ALREADY_LINKED, "message": "A different Apple ID is already linked."}],
            )

        apple = self._require_apple()
        try:
            grant = await apple.exchange_authorization_code(authorization_code, client_id=apple_identity.audience)
        except InvalidAppleCredential:
            raise ForbiddenException(
                "Invalid Apple credential",
                errors=[{"code": "INVALID_APPLE_CREDENTIAL", "message": "Invalid Apple credential"}],
            ) from None
        if grant.sub != apple_identity.sub:
            logger.warning("apple.code_subject_mismatch")
            await self._revoke_apple_token_quietly(grant.refresh_token, client_id=apple_identity.audience)
            raise ForbiddenException(
                "Invalid Apple credential",
                errors=[{"code": "INVALID_APPLE_CREDENTIAL", "message": "Invalid Apple credential"}],
            )

        try:
            async with self._users.savepoint():
                await self._identities.create(
                    user_id=user.id,
                    provider=IdentityProvider.APPLE,
                    provider_subject=apple_identity.sub,
                    provider_client_id=apple_identity.audience,
                    email_at_link=normalize_email(apple_identity.email) if apple_identity.email else None,
                    is_private_email=apple_identity.is_private_email,
                    provider_refresh_token=grant.refresh_token,
                )
        except IntegrityError:
            await self._revoke_apple_token_quietly(grant.refresh_token, client_id=apple_identity.audience)
            raise self._apple_already_linked() from None

        # Deliberately no `AuthSecurityEvent` here: its `action` is a closed
        # Literal in shared-lib that notification-service and
        # analytics-service validate strictly, so adding "APPLE_LINKED"
        # requires redeploying those consumers in step (see
        # docs/frontend-integration/01-authentication.md §5). The security
        # notice email and this log line carry the signal meanwhile.
        logger.info("auth.apple_linked", extra={"notify_user_id": str(user.id)})
        await self._publish_capability_changed(user)
        await self._notify_best_effort(
            to=user.email, message="An Apple ID was linked to your Sendlo account.", user_id=user.id
        )

    @staticmethod
    def _apple_already_linked() -> ConflictException:
        message = "This Apple ID is already linked to a different Sendlo account."
        return ConflictException(message, errors=[{"code": APPLE_ALREADY_LINKED, "message": message}])

    async def unlink_apple(self, *, user_id: uuid.UUID) -> None:
        """Same precondition as `unlink_google`: another sign-in method must
        remain.
        Apple access is revoked *first*; if Apple can't be reached the
        unlink fails (502) with nothing changed, so it is safe to retry and
        is never reported as done while Apple still honors the token."""
        self._require_apple()
        user = await self.get_current_user(user_id=user_id)
        identity = await self._identities.get_for_user(user_id=user.id, provider=IdentityProvider.APPLE)
        if identity is None:
            raise ValidationException(
                "No Apple ID is linked to this account",
                errors=[{"code": APPLE_NOT_LINKED, "message": "No Apple ID is linked to this account"}],
            )
        if user.phone_verified_at is None and user.google_id is None:
            raise ValidationException("Verify a mobile number before unlinking your Apple ID")

        if identity.provider_refresh_token:
            await self._apple.revoke_refresh_token(identity.provider_refresh_token, client_id=identity.provider_client_id)

        await self._identities.delete(identity)
        logger.info("auth.apple_unlinked", extra={"notify_user_id": str(user.id)})
        await self._publish_capability_changed(user)
        await self._notify_best_effort(
            to=user.email, message="An Apple ID was unlinked from your Sendlo account.", user_id=user.id
        )

    async def is_apple_linked(self, *, user_id: uuid.UUID) -> bool:
        return await self._identities.get_for_user(user_id=user_id, provider=IdentityProvider.APPLE) is not None

    # ------------------------------------------------------------------
    # Email / phone change (step-up, then a code sent to the new value)
    # ------------------------------------------------------------------
    def _pending_change_key(self, user_id: uuid.UUID, channel: str) -> str:
        return f"otp:pending_change:{user_id}:{channel}"

    async def change_email_start(
        self,
        *,
        user_id: uuid.UUID,
        session_id: uuid.UUID,
        new_email: str,
        otp_code: str | None = None,
        ip_address: str | None = None,
    ) -> None:
        normalized = normalize_email(new_email)
        user = await self.get_current_user(user_id=user_id)
        await self._require_step_up(user, session_id=session_id, otp_code=otp_code)
        await self._otp.request(channel="change_email", identifier=normalized, ip_address=ip_address)
        await self._redis.set_json(
            self._pending_change_key(user_id, "email"), normalized, ttl_seconds=_PENDING_CHANGE_TTL_SECONDS
        )

    async def change_email_verify(self, *, user_id: uuid.UUID, code: str) -> None:
        key = self._pending_change_key(user_id, "email")
        pending_email = await self._redis.get_json(key)
        if pending_email is None:
            raise ValidationException("No pending email change found")

        await self._otp.verify(channel="change_email", identifier=pending_email, code=code)
        user = await self.get_current_user(user_id=user_id)
        message = "An account with this email already exists"
        owner = await self._users.get_by_email(pending_email, include_deleted=True)
        if owner is not None and owner.id != user.id:
            raise _conflict(IDENTIFIER_IN_USE, message)
        old_email = user.email
        try:
            async with self._users.savepoint():
                await self._users.update_email(user, new_email=pending_email)
        except IntegrityError as exc:
            raise _conflict(IDENTIFIER_IN_USE, message) from exc
        await self._redis.delete(key)
        await self._publish(AuthSecurityEvent(user_id=str(user.id), action="EMAIL_CHANGED"))
        await self._publish_capability_changed(user)
        await self._notify_best_effort(
            to=old_email,
            message=f"Your account email was changed to {pending_email}.",
            user_id=user.id,
        )

    async def change_phone_start(
        self,
        *,
        user_id: uuid.UUID,
        session_id: uuid.UUID,
        new_phone: str,
        otp_code: str | None = None,
        ip_address: str | None = None,
    ) -> None:
        normalized = normalize_phone(new_phone)
        user = await self.get_current_user(user_id=user_id)
        await self._require_step_up(user, session_id=session_id, otp_code=otp_code)
        await self._otp.request(channel="change_phone", identifier=normalized, ip_address=ip_address)
        await self._redis.set_json(
            self._pending_change_key(user_id, "phone"), normalized, ttl_seconds=_PENDING_CHANGE_TTL_SECONDS
        )

    async def change_phone_verify(self, *, user_id: uuid.UUID, session_id: uuid.UUID, code: str) -> None:
        key = self._pending_change_key(user_id, "phone")
        pending_phone = await self._redis.get_json(key)
        if pending_phone is None:
            raise ValidationException("No pending phone change found")

        await self._otp.verify(channel="change_phone", identifier=pending_phone, code=code)
        user = await self.get_current_user(user_id=user_id)
        replaces_credential = user.phone_verified_at is not None and user.phone != pending_phone
        await self._claim_phone(user, pending_phone)
        await self._redis.delete(key)
        # The session making the change always survives it; other sessions end only when a verified number
        # was replaced (adding a first number signs no one out).
        changed = AuthSecurityEvent(
            user_id=str(user.id), action="PHONE_CHANGED",
            **self._revocation_scope(kept_session_id=session_id, sessions_revoked=replaces_credential),
        )
        if replaces_credential:
            # The number is the sign-in credential: replacing it signs other
            # devices out, as changing a password used to.
            recorded, direct = self._route_security(changed)
            await self._sessions.revoke_all_for_user_except(
                user.id, keep_session_id=session_id, outbox_events=recorded
            )
        else:
            # Nothing was revoked, so there is no revocation to record it with.
            direct = [changed]
        for event in direct:
            await self._publish(event)
        await self._publish_capability_changed(user)
        await self._notify_best_effort(
            to=user.email,
            message=f"Your account phone number was changed to {pending_phone}.",
            user_id=user.id,
        )

    # ------------------------------------------------------------------
    # Sessions / login history
    # ------------------------------------------------------------------
    async def list_sessions(self, *, user_id: uuid.UUID) -> list:
        return await self._sessions.list_active_for_user(user_id)

    async def revoke_all_sessions(self, *, user_id: uuid.UUID) -> None:
        # "Sign out everywhere" includes the device asking: no session is kept.
        recorded, direct = self._route_security(
            AuthSecurityEvent(
                user_id=str(user_id), action="SESSIONS_REVOKED", **self._revocation_scope(sessions_revoked=True)
            )
        )
        await self._sessions.revoke_all_for_user(user_id, outbox_events=recorded)
        for event in direct:
            await self._publish(event)
        user = await self.get_current_user(user_id=user_id)
        await self._notify_best_effort(
            to=user.email, message="All devices were logged out of your account.", user_id=user.id
        )

    async def login_history(self, *, user_id: uuid.UUID) -> list[dict]:
        sessions = await self._sessions.list_recent_for_user(user_id)
        return [
            {
                "browser": session.browser,
                "os": session.os,
                "login_method": session.login_method,
                "created_at": session.created_at,
                "last_seen_at": session.last_seen_at,
                "active": session.revoked_at is None,
            }
            for session in sessions
        ]

    # ------------------------------------------------------------------
    # Refresh / logout / profile (unchanged from Milestone 2/3)
    # ------------------------------------------------------------------
    async def refresh(
        self,
        *,
        raw_refresh_token: str,
        operation_id: uuid.UUID | None = None,
        ip_address: str | None = None,
    ) -> TokenResponse:
        """Rotate a refresh token, or return the latest rotation's result again.

        A consumed token ends the session (theft can't be told from a mistake),
        with one exception: the client lost the answer to the latest rotation and
        repeats it with the same `operation_id`. The id is random and known only
        to the client that sent it, so the token alone is never enough. It gets
        the same successor, not another one, so the session never has two valid
        refresh tokens; once that successor has been used, this ends too.
        """
        try:
            payload = decode_token(
                raw_refresh_token,
                secret_key=self._settings.jwt_secret_key,
                algorithm=self._settings.jwt_algorithm,
                issuer=self._settings.jwt_issuer,
                audience=self._settings.jwt_audience,
            )
        except pyjwt.PyJWTError as exc:
            raise UnauthorizedException("Invalid or expired refresh token") from exc

        if payload.type != TokenType.REFRESH or payload.sid is None:
            raise UnauthorizedException("Invalid refresh token")

        # Locked until this request commits or rolls back: everything below
        # decides on the row as it is now, and nobody else changes it meanwhile.
        session_record = await self._sessions.get_locked_by_id(uuid.UUID(payload.sid))
        if session_record is None or session_record.revoked_at is not None:
            raise UnauthorizedException("Session has been revoked")

        presented_hash = hash_refresh_token(raw_refresh_token)
        operation_hash = hash_operation_id(operation_id) if operation_id is not None else None
        if presented_hash != session_record.refresh_token_hash:
            return await self._replay_or_revoke(
                session_record, presented_hash=presented_hash, operation_hash=operation_hash
            )

        await self._require_refreshable(session_record)

        # Whole seconds, as in the JWT, so that the same token can be built again.
        issued_at = datetime.now(timezone.utc).replace(microsecond=0)
        expires_at = issued_at + timedelta(days=self._settings.refresh_token_expire_days)
        token_jti = uuid.uuid4()
        new_refresh_token = self._session_refresh_token(
            session_record, token_jti=token_jti, issued_at=issued_at, expires_at=expires_at
        )
        tokens = self._refreshed_tokens(session_record, refresh_token=new_refresh_token)
        # Commits. Nothing after it can fail, and nothing is returned before it.
        await self._sessions.rotate(
            session_record,
            new_refresh_token_hash=hash_refresh_token(new_refresh_token),
            new_expires_at=expires_at,
            rotated_from_hash=presented_hash,
            operation_hash=operation_hash,
            token_jti=token_jti,
            issued_at=issued_at,
            ip_address=ip_address,
        )
        return tokens

    async def _replay_or_revoke(
        self, session_record: Session, *, presented_hash: str, operation_hash: str | None
    ) -> TokenResponse:
        """A consumed refresh token was presented. `session_record` is locked."""
        reason = self._replay_refusal(session_record, presented_hash=presented_hash, operation_hash=operation_hash)
        if reason is None:
            await self._require_refreshable(session_record)
            successor = self._session_refresh_token(
                session_record,
                token_jti=session_record.rotation_token_jti,
                issued_at=session_record.rotation_issued_at,
                expires_at=session_record.expires_at,
            )
            # Also catches a rotation by an older version of this service, which
            # leaves the `rotat*` columns describing the one before it.
            if hash_refresh_token(successor) == session_record.refresh_token_hash:
                tokens = self._refreshed_tokens(session_record, refresh_token=successor)
                # Everything has been decided and nothing was written. As after
                # a rotation, the row isn't kept locked while the answer is sent.
                await self._sessions.release_lock()
                logger.info("auth.refresh_replayed", extra={"session_id": str(session_record.id)})
                return tokens
            reason = "REBUILD_MISMATCH"

        # Rotated out, and not a repeat of the latest rotation: a bug or a
        # stolen/replayed token. Revoke the whole session defensively rather
        # than silently rejecting.
        session_id = str(session_record.id)
        await self._sessions.revoke(
            session_record,
            outbox_events=self._session_revoked(
                session_record.user_id, reason="REFRESH_REUSE", session_id=session_record.id
            ),
        )
        # The reason is for operators only: the client isn't told what was wrong.
        logger.warning("auth.refresh_token_reuse_detected", extra={"session_id": session_id, "reason": reason})
        raise UnauthorizedException("Refresh token reuse detected; session revoked")

    def _replay_refusal(
        self, session_record: Session, *, presented_hash: str, operation_hash: str | None
    ) -> str | None:
        """Why this isn't a repeat of the latest rotation; None when it is."""
        if session_record.rotated_from_hash != presented_hash:
            return "NOT_LATEST"  # an older token, or its successor has been used
        if operation_hash is None or session_record.rotation_operation_hash is None:
            return "NO_KEY"
        if not hmac.compare_digest(operation_hash, session_record.rotation_operation_hash):
            return "KEY_MISMATCH"
        if not self._settings.refresh_replay_enabled:
            return "REPLAY_DISABLED"
        if session_record.rotation_token_jti is None or session_record.rotation_issued_at is None:
            return "REBUILD_MISMATCH"
        return None

    async def _require_refreshable(self, session_record: Session) -> None:
        """The session hasn't expired and its account may still sign in."""
        if session_record.expires_at < datetime.now(timezone.utc):
            raise UnauthorizedException("Refresh token has expired")

        user = await self._users.get_by_id(session_record.user_id)
        if user is None or not user.is_active or user.deletion_requested_at is not None:
            raise UnauthorizedException("Account is no longer active")

    def _session_refresh_token(
        self, session_record: Session, *, token_jti: uuid.UUID, issued_at: datetime, expires_at: datetime
    ) -> str:
        """The same arguments always give the same token."""
        return create_refresh_token(
            subject=str(session_record.user_id),
            secret_key=self._settings.jwt_secret_key,
            algorithm=self._settings.jwt_algorithm,
            session_id=str(session_record.id),
            issuer=self._settings.jwt_issuer,
            audience=self._settings.jwt_audience,
            token_id=str(token_jti),
            issued_at=issued_at,
            expires_at=expires_at,
        )

    def _refreshed_tokens(self, session_record: Session, *, refresh_token: str) -> TokenResponse:
        access_token = create_access_token(
            subject=str(session_record.user_id),
            secret_key=self._settings.jwt_secret_key,
            algorithm=self._settings.jwt_algorithm,
            expires_minutes=self._settings.access_token_expire_minutes,
            session_id=str(session_record.id),
            issuer=self._settings.jwt_issuer,
            audience=self._settings.jwt_audience,
        )
        return TokenResponse(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_in=self._settings.access_token_expire_minutes * 60,
        )

    async def logout(self, *, session_id: uuid.UUID) -> None:
        """Idempotent: revoking an already-revoked or unknown session is not an error."""
        session_record = await self._sessions.get_by_id(session_id)
        if session_record is not None and session_record.revoked_at is None:
            await self._sessions.revoke(
                session_record,
                outbox_events=self._session_revoked(
                    session_record.user_id, reason="LOGOUT", session_id=session_record.id
                ),
            )

    async def get_current_user(self, *, user_id: uuid.UUID) -> User:
        user = await self._users.get_by_id(user_id)
        if user is None:
            raise UnauthorizedException("Account no longer exists")
        # Sendlo V1.1: closes auth-service's own share of the ≤15-minute
        # access-token window — every JWT-authenticated /auth/* route that
        # loads the current user refuses once deletion has been requested.
        if user.deletion_requested_at is not None:
            raise UnauthorizedException("Account deletion is pending")
        return user

    # ------------------------------------------------------------------
    # Profile Management (name + avatar)
    # ------------------------------------------------------------------
    async def update_profile_name(self, *, user_id: uuid.UUID, name: str) -> User:
        user = await self.get_current_user(user_id=user_id)
        cleaned = sanitize_text(name)
        if not cleaned:
            raise ValidationException("Name must not be empty", errors=[{"field": "name", "message": "required"}])
        await self._users.update_name(user, new_name=cleaned)
        return user

    async def upload_avatar(self, *, user_id: uuid.UUID, raw_bytes: bytes) -> User:
        """Unlike `_sync_google_avatar`, a bad upload here is a real,
        user-actionable error (raised, not swallowed) — the creator is
        directly waiting on this request's result.
        """
        user = await self.get_current_user(user_id=user_id)
        new_url = await self._avatars.process_and_store(raw_bytes=raw_bytes, user_id=user.id)
        old_url = user.avatar_url
        await self._users.update_avatar(user, url=new_url, source=AvatarSource.UPLOADED)
        await self._avatars.delete_previous(old_url=old_url)
        return user

    async def remove_avatar(self, *, user_id: uuid.UUID) -> User:
        user = await self.get_current_user(user_id=user_id)
        old_url = user.avatar_url
        await self._users.clear_avatar(user)
        await self._avatars.delete_previous(old_url=old_url)
        return user

    async def _issue_new_session(
        self,
        *,
        user: User,
        login_method: str,
        ip_address: str | None,
        device_id: str | None,
        device_name: str | None,
        user_agent: str | None,
    ) -> "_NewSession":
        session_id = uuid.uuid4()
        browser, os_family = _parse_device(user_agent)

        refresh_token = create_refresh_token(
            subject=str(user.id),
            secret_key=self._settings.jwt_secret_key,
            algorithm=self._settings.jwt_algorithm,
            expires_days=self._settings.refresh_token_expire_days,
            session_id=str(session_id),
            issuer=self._settings.jwt_issuer,
            audience=self._settings.jwt_audience,
        )
        expires_at = datetime.now(timezone.utc) + timedelta(
            days=self._settings.refresh_token_expire_days
        )
        await self._sessions.create(
            session_id=session_id,
            user_id=user.id,
            refresh_token_hash=hash_refresh_token(refresh_token),
            expires_at=expires_at,
            login_method=login_method,
            device_id=device_id,
            device_name=device_name,
            ip_address=ip_address,
            user_agent=user_agent,
            browser=browser,
            os=os_family,
        )

        access_token = create_access_token(
            subject=str(user.id),
            secret_key=self._settings.jwt_secret_key,
            algorithm=self._settings.jwt_algorithm,
            expires_minutes=self._settings.access_token_expire_minutes,
            session_id=str(session_id),
            issuer=self._settings.jwt_issuer,
            audience=self._settings.jwt_audience,
        )

        tokens = TokenResponse(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_in=self._settings.access_token_expire_minutes * 60,
        )
        return _NewSession(tokens=tokens, session_id=str(session_id))


def _apple_display_name(given_name: str | None, family_name: str | None) -> str | None:
    """Apple only sends the name on the very first authorization, and only
    to the client (never in the identity token) — so it is client-supplied,
    cosmetic profile data: sanitized, length-capped, never used for any
    identity or authorization decision."""
    parts = [sanitize_text(part) for part in (given_name, family_name) if part]
    name = " ".join(part for part in parts if part).strip()
    return name[:255] or None


class _NewSession:
    """Internal carrier so callers can publish `UserLoggedInEvent` with the
    new session id without parsing it back out of a JWT.
    """

    def __init__(self, *, tokens: TokenResponse, session_id: str) -> None:
        self.tokens = tokens
        self.session_id = session_id
