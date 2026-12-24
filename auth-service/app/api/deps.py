"""FastAPI dependency wiring for auth-service's routes.

Routes depend on `get_auth_service`/`get_current_user_id`/`get_current_token`
rather than constructing repositories or decoding JWTs themselves — keeps
"no business logic in routes" enforceable at a glance.
"""

import uuid

from fastapi import Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.external_clients import (
    apple_identity_client,
    avatar_purge_storage,
    avatar_service,
    email_sender,
    google_oauth_client,
    sms_sender,
)
from app.core.rabbitmq import event_publisher
from app.core.redis import redis_client
from app.db.session import get_db
from app.repositories.account_deletion_request_repository import AccountDeletionRequestRepository
from app.repositories.login_attempt_repository import LoginAttemptRepository
from app.repositories.session_repository import SessionRepository
from app.repositories.user_identity_repository import UserIdentityRepository
from app.repositories.user_repository import UserRepository
from app.services.account_deletion_service import AccountDeletionService
from app.services.admin_user_service import AdminUserService
from app.services.auth_service import AuthService
from app.services.deletion_notification_service import DeletionNotificationService
from app.services.deletion_session import DeletionSessionStore
from app.services.otp_service import OtpService
from app.services.registration_session import RegistrationSessionStore
from app.services.restriction_enforcement import RestrictionEnforcementCheck
from sendlo_shared.security import (
    TokenPayload,
    build_admin_service_auth_dependency,
    build_current_token_dependency,
    build_service_auth_dependency,
)

settings = get_settings()

otp_service = OtpService(redis_client, settings, email_sender=email_sender, sms_sender=sms_sender)
registration_sessions = RegistrationSessionStore(redis_client, settings)
deletion_sessions = DeletionSessionStore(redis_client, settings)
restriction_enforcement = RestrictionEnforcementCheck(settings)


def require_apple_sign_in_enabled() -> None:
    """While `APPLE_SIGN_IN_ENABLED` is off, every /auth/apple/* route is
    indistinguishable from a route that doesn't exist (same 404 the app
    returns for any unknown path). Listed first in each route's
    dependencies, so a disabled route consumes no rate-limit budget."""
    if not settings.apple_sign_in_enabled:
        raise HTTPException(status_code=404, detail="Not Found")


def require_account_deletion_enabled() -> None:
    """Sendlo V1.1: while `ACCOUNT_DELETION_ENABLED` is off (the default),
    every creator-facing and public deletion route is indistinguishable
    from an unknown path. Listed first so a disabled route consumes no
    rate-limit budget. Internal admin/worker routes are NOT gated — see
    `Settings.account_deletion_enabled`."""
    if not settings.account_deletion_enabled:
        raise HTTPException(status_code=404, detail="Not Found")


def get_account_deletion_service(db: AsyncSession = Depends(get_db)) -> AccountDeletionService:
    return AccountDeletionService(
        request_repo=AccountDeletionRequestRepository(db),
        user_repo=UserRepository(db),
        session_repo=SessionRepository(db),
        otp_service=otp_service,
        deletion_sessions=deletion_sessions,
        enforcement=restriction_enforcement,
        event_publisher=event_publisher,
    )


def get_auth_service(db: AsyncSession = Depends(get_db)) -> AuthService:
    return AuthService(
        settings=settings,
        user_repo=UserRepository(db),
        identity_repo=UserIdentityRepository(db),
        apple_client=apple_identity_client,
        session_repo=SessionRepository(db),
        login_attempt_repo=LoginAttemptRepository(db),
        otp_service=otp_service,
        registration_sessions=registration_sessions,
        email_sender=email_sender,
        google_oauth_client=google_oauth_client,
        avatar_service=avatar_service,
        redis_client=redis_client,
        event_publisher=event_publisher,
    )


get_current_token = build_current_token_dependency(
    secret_key=settings.jwt_secret_key,
    algorithm=settings.jwt_algorithm,
    issuer=settings.jwt_issuer,
    audience=settings.jwt_audience,
)


async def get_current_user_id(token: TokenPayload = Depends(get_current_token)) -> uuid.UUID:
    return uuid.UUID(token.sub)


async def get_current_session_id(token: TokenPayload = Depends(get_current_token)) -> uuid.UUID:
    return uuid.UUID(token.sid)


# Gates `app/api/v1/internal_users.py` — the admin-scoped, paginated user
# listing consumed only by admin-service (see that module's docstring for
# why creator JWT auth doesn't apply here at all).
get_admin_service_caller = build_admin_service_auth_dependency(
    expected_credential=settings.admin_service_credential
)

# Notification Platform project, Gate 2: gates `GET /internal/users/{id}/
# contact-info` — a plain internal peer-service lookup (notification-service
# resolving a recipient's email/phone to dispatch a notification), not an
# admin-initiated action, so the admin-identity/acting-admin requirements
# `get_admin_service_caller` enforces don't apply here. See
# `build_service_auth_dependency`'s docstring.
get_service_caller = build_service_auth_dependency(expected_credential=settings.admin_service_credential)


def get_admin_user_service(db: AsyncSession = Depends(get_db)) -> AdminUserService:
    return AdminUserService(
        user_repo=UserRepository(db),
        session_repo=SessionRepository(db),
        event_publisher=event_publisher,
        identity_repo=UserIdentityRepository(db),
        apple_client=apple_identity_client,
        avatar_storage=avatar_purge_storage,
    )


def get_deletion_notification_service(db: AsyncSession = Depends(get_db)) -> DeletionNotificationService:
    """Sendlo V1.1.4: durable account-deletion notification dispatcher."""
    return DeletionNotificationService(
        settings=settings, request_repo=AccountDeletionRequestRepository(db), email_sender=email_sender, session=db
    )
