"""Is a connected number really able to receive messages? (WA-3)

Meta sends webhooks only for WABAs that Sendlo's app is subscribed to, and only
while the customer's token is valid. This module asks Meta both questions,
subscribes the app where it is missing, and stores the answer.

- `check_credentials` runs before a connect stores anything.
- `check_account` runs right after a connect, and later from
  `check_due_accounts`, a loop in `whatsapp-outbound-worker`. The loop finishes
  subscriptions that failed for a passing reason and restores lost ones.

Two rules keep the stored answer honest. A failure on Meta's or Sendlo's side
never marks the customer's token as bad. And a result is dropped if the owner
reconnected or disconnected while Meta was being asked.
"""

import random
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app.core.config import Settings
from app.models.enums import AccountAuthStatus, SubscriptionStatus
from app.models.whatsapp_account import WhatsAppAccount
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.services.whatsapp_client import MetaRequestError, WhatsAppClient
from sendlo_shared.account_restrictions import AccountRestrictionGate
from sendlo_shared.database import Database
from sendlo_shared.logging import get_logger
from sendlo_shared.utils import capped_exponential_backoff_seconds

logger = get_logger("whatsapp-service.account_health")

# https://developers.facebook.com/documentation/business-messaging/whatsapp/webhooks/overview
REQUIRED_PERMISSIONS = ("whatsapp_business_management", "whatsapp_business_messaging")

# Longer than one check can take, so a second worker never repeats a running one.
_CLAIM_SECONDS = 300
_BATCH_SIZE = 20


@dataclass(frozen=True)
class CheckResult:
    """`None` means Meta gave no usable answer to that question; the stored value stays."""

    auth_status: AccountAuthStatus | None
    subscription_status: SubscriptionStatus | None
    error_code: int | None = None
    # False: ask again soon instead of at the next regular check.
    complete: bool = True


async def check_credentials(
    client: WhatsAppClient, *, waba_id: str, phone_number_id: str, access_token: str
) -> tuple[AccountAuthStatus, int | None]:
    """Raises `MetaRequestError` when Meta gives no verdict on the customer's credentials."""
    token = await client.inspect_token(access_token)
    if token is None:
        return AccountAuthStatus.WRONG_APP, None
    if not token.is_valid:
        return AccountAuthStatus.INVALID_TOKEN, token.error_code
    if token.app_id != client.meta_app_id:
        return AccountAuthStatus.WRONG_APP, None
    for permission in REQUIRED_PERMISSIONS:
        limited_to = token.limited_to.get(permission)
        if permission not in token.scopes or (limited_to is not None and waba_id not in limited_to):
            return AccountAuthStatus.MISSING_PERMISSION, None
    try:
        belongs = await client.waba_has_phone_number(
            access_token=access_token, waba_id=waba_id, phone_number_id=phone_number_id
        )
    except MetaRequestError as exc:
        if exc.permanent:
            return AccountAuthStatus.MISSING_PERMISSION, exc.code
        raise
    return (AccountAuthStatus.OK if belongs else AccountAuthStatus.WRONG_NUMBER), None


async def _ensure_subscribed(
    client: WhatsAppClient, *, waba_id: str, access_token: str
) -> tuple[SubscriptionStatus | None, int | None]:
    """Looks first and subscribes only if needed: Meta does not document that repeating the call is harmless. Only
    Meta listing the app counts as subscribed, not the answer to the subscribe call."""
    try:
        if await client.is_app_subscribed(access_token=access_token, waba_id=waba_id):
            return SubscriptionStatus.SUBSCRIBED, None
    except MetaRequestError as exc:
        return (SubscriptionStatus.FAILED if exc.permanent else None), exc.code
    try:
        await client.subscribe_app(access_token=access_token, waba_id=waba_id)
        if await client.is_app_subscribed(access_token=access_token, waba_id=waba_id):
            return SubscriptionStatus.SUBSCRIBED, None
    except MetaRequestError as exc:
        return (SubscriptionStatus.FAILED if exc.permanent else SubscriptionStatus.PENDING), exc.code
    return SubscriptionStatus.PENDING, None


async def _ask_meta(client: WhatsAppClient, account: WhatsAppAccount, *, credentials_checked: bool) -> CheckResult:
    credentials = {"waba_id": account.waba_id, "access_token": account.access_token}
    if not credentials_checked:
        try:
            auth_status, code = await check_credentials(
                client, phone_number_id=account.phone_number_id, **credentials
            )
        except MetaRequestError as exc:
            return CheckResult(None, None, exc.code, complete=False)
        if auth_status is not AccountAuthStatus.OK:
            return CheckResult(auth_status, None, code)
    subscription_status, code = await _ensure_subscribed(client, **credentials)
    complete = subscription_status in (SubscriptionStatus.SUBSCRIBED, SubscriptionStatus.FAILED)
    return CheckResult(AccountAuthStatus.OK, subscription_status, code, complete)


def _next_check(result: CheckResult, *, failures: int, settings: Settings, now: datetime) -> datetime:
    if not result.complete:
        return now + timedelta(seconds=capped_exponential_backoff_seconds(min(failures, 10)))
    # Spread out, so accounts connected together don't stay in step.
    return now + timedelta(seconds=settings.whatsapp_account_check_interval_seconds * random.uniform(0.9, 1.1))


async def check_account(
    accounts: WhatsAppAccountRepository,
    client: WhatsAppClient,
    settings: Settings,
    account: WhatsAppAccount,
    *,
    credentials_checked: bool = False,
) -> WhatsAppAccount | None:
    """Ask Meta about one connected account and store the answer. Commits; no transaction is open during the calls.
    Returns the account as stored, or `None` if it was reconnected, disconnected or deleted meanwhile."""
    await accounts.commit()
    account_id, connected_at = account.id, account.connected_at
    result = await _ask_meta(client, account, credentials_checked=credentials_checked)

    now = datetime.now(timezone.utc)
    stored = await accounts.lock_unchanged_connection(account_id, connected_at=connected_at)
    if stored is None:
        await accounts.commit()
        logger.info("whatsapp_account.check_outdated", extra={"whatsapp_account_id": str(account_id)})
        return None
    if result.auth_status is not None:
        stored.auth_status = result.auth_status.value
    if result.subscription_status is not None:
        stored.subscription_status = result.subscription_status.value
    elif not result.complete and stored.subscription_status == SubscriptionStatus.UNKNOWN:
        stored.subscription_status = SubscriptionStatus.PENDING.value
    stored.health_error_code = result.error_code
    stored.health_failures = 0 if result.complete else stored.health_failures + 1
    stored.health_checked_at = now
    stored.health_next_check_at = _next_check(result, failures=stored.health_failures, settings=settings, now=now)
    await accounts.commit()
    logger.info(
        "whatsapp_account.checked",
        extra={
            "whatsapp_account_id": str(account_id),
            "auth_status": stored.auth_status,
            "subscription_status": stored.subscription_status,
            "health": stored.health.value,
            "meta_error_code": result.error_code,
            "failures": stored.health_failures,
        },
    )
    return stored


async def check_due_accounts(
    database: Database, client: WhatsAppClient, settings: Settings, gate: AccountRestrictionGate
) -> int:
    """One pass over the connected accounts whose next check is due. Never calls Meta for a restricted owner, or
    while restriction state is unknown."""
    if client.meta_app_id is None:
        return 0
    restricted = await gate.restricted_set()
    if restricted is None:
        logger.warning("whatsapp_account.checks_deferred_restriction_unknown")
        return 0
    async with database.session_scope() as session:
        due = await WhatsAppAccountRepository(session).claim_due_checks(
            until=datetime.now(timezone.utc) + timedelta(seconds=_CLAIM_SECONDS),
            exclude_user_ids={uuid.UUID(user_id) for user_id in restricted},
            limit=_BATCH_SIZE,
        )
    for account in due:
        try:
            async with database.session_scope() as session:
                await check_account(WhatsAppAccountRepository(session), client, settings, account)
        except Exception as exc:  # noqa: BLE001 - one account must not stop the others; its claim expires
            logger.exception(
                "whatsapp_account.check_failed",
                extra={"whatsapp_account_id": str(account.id), "exception_type": type(exc).__name__},
            )
    return len(due)
