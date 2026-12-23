"""Keeps Instagram Login long-lived access tokens alive.

Instagram Login tokens expire ~60 days after issuance and must be actively
refreshed before then — a genuinely new operational requirement introduced
by this migration. Under the old Facebook Login for Business flow, the
token actually stored was a Facebook Page access token, which is
effectively non-expiring in practice, so no such worker ever existed
(`InstagramGraphClient.refresh_long_lived_token` was dead code, never
called by anything).

Meta requires a token be at least 24h old before it can be refreshed, and a
refresh must happen before the 60-day expiry — this worker polls for
accounts whose token expires within `token_refresh_before_expiry_days` and
refreshes them, well inside that window on both sides.

What a failed refresh does to the account depends on `TokenRefreshFailure`
(see `graph_client._classify_refresh_error`):

- REAUTH_REQUIRED: Meta confirmed that the token is dead or a permission is
  gone. The account is disconnected and the creator has to reconnect.
- TEMPORARY / UNKNOWN: the account and its token stay exactly as they are and
  the refresh is tried again with backoff. Once the attempts run out (or at
  once, if the failure is UNKNOWN) it is marked `needs_attention`, for
  operators; it is still tried once a day until `_RETRY_WINDOW` is over.

Retry state lives in Redis, so it survives a restart of this worker. Losing
it is harmless: the backoff starts over.

Runs as its own process (see `__main__` below / the
`token-refresh-worker` service in docker-compose), separate from the API
process and every other worker — a slow Meta API call here must never
affect OAuth connects, comment automation, or DM delivery.
"""

import asyncio
import contextlib
import random
import uuid
from datetime import datetime, timedelta

from redis.exceptions import RedisError

import app.core.account_restriction as account_restriction
from app.core.config import Settings, get_settings
from app.core.graph_client import graph_client
from app.core.rabbitmq import event_publisher, rabbitmq_client
from app.core.redis import redis_client
from app.db.session import database
from app.models.instagram_account import InstagramAccount
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.services.account_cache import cache_account_mapping
from app.services.graph_client import TokenRefreshError, TokenRefreshFailure
from sendlo_shared.event_bus import InstagramStatusChangedEvent
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.utils import capped_exponential_backoff_seconds, utcnow
from sendlo_shared.worker_shutdown import run_worker, shutdown_requested, shutdown_sleep, until_shutdown

logger = get_logger("instagram-service.token_refresh_worker")

_RETRY_KEY = "instagram_token_refresh:retry:{account_id}"
_PAUSE_KEY = "instagram_token_refresh:paused"
# Far longer than one refresh takes; only matters if a worker dies mid-refresh.
_CLAIM_SECONDS = 300
_DAY_SECONDS = 24 * 60 * 60
# Longer than the 10 days before expiry in which refreshing starts, so the
# last attempts are made after expiry, when Meta can confirm the token is dead.
_RETRY_WINDOW = timedelta(days=14)
_RETRY_STATE_TTL_SECONDS = 30 * _DAY_SECONDS
# So many temporary failures in a row mean Meta or the network is down: leave
# the other accounts for the next pass instead of failing them one by one.
_MAX_CONSECUTIVE_FAILURES = 5
# 17 limits one Instagram user, unlike Meta's other limits.
_USER_RATE_LIMIT_CODE = 17
_APP_RATE_LIMIT_CODES = frozenset({4, 341})


def _connection(account: InstagramAccount) -> str:
    """Changes whenever a token is stored, so that retry state recorded for a
    previous token is never applied to a newer one."""
    return account.last_refreshed_at.isoformat() if account.last_refreshed_at else ""


async def _get_retry_state(account: InstagramAccount) -> dict | None:
    state = await redis_client.get_json(_RETRY_KEY.format(account_id=account.id))
    return state if state and state["connection"] == _connection(account) else None


def _is_waiting(state: dict | None) -> bool:
    if state is None:
        return False
    next_attempt_at = state["next_attempt_at"]
    return next_attempt_at is None or datetime.fromisoformat(next_attempt_at) > utcnow()


async def _schedule_retry(
    account: InstagramAccount, state: dict | None, exc: TokenRefreshError, *, settings: Settings
) -> None:
    """Keep the account connected, and remember when to try again."""
    now = utcnow()
    attempts = state["attempts"] + 1 if state else 1
    first_failed_at = datetime.fromisoformat(state["first_failed_at"]) if state else now
    exhausted = attempts >= settings.token_refresh_max_attempts
    needs_attention = (
        exhausted or exc.failure is TokenRefreshFailure.UNKNOWN or bool(state and state["needs_attention"])
    )

    if exhausted:
        delay: float = _DAY_SECONDS
    else:
        delay = capped_exponential_backoff_seconds(
            attempts,
            base_seconds=settings.token_refresh_retry_base_seconds,
            max_seconds=settings.token_refresh_retry_max_seconds,
        )
    delay += random.uniform(0, delay / 4)
    # At most a day, because the token keeps ageing meanwhile.
    retry_after = min(exc.retry_after_seconds or 0, _DAY_SECONDS)
    delay = max(delay, retry_after)
    next_attempt_at = None if now - first_failed_at >= _RETRY_WINDOW else (now + timedelta(seconds=delay)).isoformat()

    await redis_client.set_json(
        _RETRY_KEY.format(account_id=account.id),
        {
            "connection": _connection(account),
            "attempts": attempts,
            "first_failed_at": first_failed_at.isoformat(),
            "next_attempt_at": next_attempt_at,
            "needs_attention": needs_attention,
            "failure": exc.failure.value,
            "error_code": exc.error_code,
        },
        ttl_seconds=_RETRY_STATE_TTL_SECONDS,
    )
    if exc.error_code != _USER_RATE_LIMIT_CODE and (exc.status == 429 or exc.error_code in _APP_RATE_LIMIT_CODES):
        pause = max(int(retry_after), settings.token_refresh_retry_base_seconds)
        await redis_client.client.set(_PAUSE_KEY, "1", ex=pause)

    details = {
        **_failure_fields(account, exc),
        "attempts": attempts,
        "next_attempt_at": next_attempt_at,
    }
    logger.warning("token_refresh.failed", extra={**details, "needs_attention": needs_attention})
    if needs_attention:
        logger.error("token_refresh.needs_attention", extra={**details, "token_expires_at": account.token_expires_at})


def _failure_fields(account: InstagramAccount, exc: TokenRefreshError) -> dict:
    return {
        "instagram_account_id": str(account.id),
        "failure": exc.failure.value,
        "status": exc.status,
        "error_code": exc.error_code,
        "error_subcode": exc.error_subcode,
        "error": str(exc),
    }


async def _get_unchanged(
    account: InstagramAccount, *, account_repo: InstagramAccountRepository
) -> InstagramAccount | None:
    """The account, locked, if it is still the connection that was sent to
    Meta. A disconnect or a reconnect made in the meantime wins."""
    current = await account_repo.get_locked_by_id(account.id)
    if current is not None and current.connected and current.access_token == account.access_token:
        return current
    logger.info("token_refresh.superseded", extra={"instagram_account_id": str(account.id)})
    return None


async def _require_reauthentication(account: InstagramAccount, exc: TokenRefreshError) -> None:
    """Meta confirmed that the stored token is no longer usable: mark the
    account disconnected rather than silently leaving a dead token in place,
    so the capability gate and automation engine both see accurate state.
    """
    async with database.session_scope() as session:
        account_repo = InstagramAccountRepository(session)
        current = await _get_unchanged(account, account_repo=account_repo)
        if current is None:
            return
        await account_repo.disconnect(current)
        # Before the commit: if either fails, the account stays connected and
        # the next pass does all of this again, so the event can't get lost.
        await cache_account_mapping(redis_client, current)
        await event_publisher.publish(
            InstagramStatusChangedEvent(
                user_id=str(current.user_id), connected=False, token_expired=True,
                instagram_account_id=str(current.id), username=current.username, reason="token_refresh_failed",
            )
        )
    logger.error("token_refresh.failed", extra=_failure_fields(account, exc))


async def _store_refreshed_token(account: InstagramAccount, new_token: str, expires_in: int | None) -> None:
    async with database.session_scope() as session:
        account_repo = InstagramAccountRepository(session)
        current = await _get_unchanged(account, account_repo=account_repo)
        if current is None:
            return
        current.access_token = new_token
        current.token_expires_at = utcnow() + timedelta(seconds=expires_in) if expires_in is not None else None
        current.last_refreshed_at = utcnow()
        await account_repo.save(current)
        # While the row is locked, so this can't overtake the event of a
        # disconnect that comes right after. Unlike there, a failure must not
        # undo anything: the renewed token is worth more than the event.
        try:
            await event_publisher.publish(
                InstagramStatusChangedEvent(
                    user_id=str(current.user_id), connected=True, token_expired=False,
                    instagram_account_id=str(current.id), username=current.username, reason="token_refreshed",
                )
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "token_refresh.status_event_failed",
                extra={"instagram_account_id": str(account.id), "error_type": type(exc).__name__},
            )
    logger.info(
        "token_refresh.succeeded",
        extra={"instagram_account_id": str(account.id), "expires_in": expires_in},
    )
    await redis_client.delete(_RETRY_KEY.format(account_id=account.id))


async def _refresh_one(
    account_id: uuid.UUID, *, cutoff: datetime, settings: Settings
) -> tuple[bool, TokenRefreshFailure | None]:
    """Returns whether Meta was asked, and how that failed, if it did.

    Only one worker at a time refreshes an account. If a claim ever runs out
    early, `_get_unchanged` still keeps the slower worker from overwriting
    the faster one's result.
    """
    claim = f"instagram_token_refresh:{account_id}"
    if not await redis_client.acquire_idempotency_lock(claim, ttl_seconds=_CLAIM_SECONDS):
        return False, None
    try:
        # Read after claiming: another worker may just have finished this one.
        # No transaction stays open during the call to Meta.
        async with database.session_scope() as session:
            account = await InstagramAccountRepository(session).get_by_id(account_id)
        if (
            account is None
            or not account.connected
            or account.token_expires_at is None
            or account.token_expires_at > cutoff
        ):
            return False, None
        state = await _get_retry_state(account)
        if _is_waiting(state):
            return False, None

        try:
            new_token, expires_in = await graph_client.refresh_long_lived_token(current_token=account.access_token)
        except TokenRefreshError as exc:
            if exc.failure is TokenRefreshFailure.REAUTH_REQUIRED:
                await _require_reauthentication(account, exc)
            else:
                await _schedule_retry(account, state, exc, settings=settings)
            return True, exc.failure
        await _store_refreshed_token(account, new_token, expires_in)
        return True, None
    finally:
        await redis_client.release_idempotency_lock(claim)


async def run_once(*, settings: Settings | None = None) -> int:
    """Process every account due a refresh. Returns how many were attempted.

    Split out from `run_forever` so tests can drive exactly one pass
    deterministically — same reasoning as every other worker's `run_once`.

    H1 / H-A (2026-11-24): a token refresh is a Meta call made on the owner's
    behalf, so a restricted owner's account (open deletion request, locked by a
    hard delete, or deleted within auth-service's tombstone window) is skipped —
    its credential is not renewed. Unknown restriction state skips the whole
    pass (fail closed: no Meta call). Neither those nor accounts waiting for
    their next attempt are counted.
    """
    settings = settings or get_settings()
    cutoff = utcnow() + timedelta(days=settings.token_refresh_before_expiry_days)

    restricted = await account_restriction.restriction_gate.restricted_set()
    if restricted is None:
        logger.warning("token_refresh.deferred_restriction_unknown")
        return 0

    async with database.session_scope() as session:
        due = await InstagramAccountRepository(session).list_token_refresh_due(cutoff)

    attempted = consecutive_failures = 0
    for account_id, user_id in until_shutdown(due):
        if str(user_id) in restricted:
            logger.info("token_refresh.skipped_account_restricted", extra={"instagram_account_id": str(account_id)})
            continue
        try:
            if await redis_client.client.exists(_PAUSE_KEY):
                logger.warning("token_refresh.paused_rate_limited")
                break
            asked, failure = await _refresh_one(account_id, cutoff=cutoff, settings=settings)
        except RedisError as exc:
            # Without the retry state nobody knows who may be tried already.
            logger.error("token_refresh.deferred_redis_unavailable", extra={"error_type": type(exc).__name__})
            break
        except Exception as exc:  # noqa: BLE001 - one account must not stop the others
            logger.error(
                "token_refresh.unexpected_error",
                extra={"instagram_account_id": str(account_id), "error_type": type(exc).__name__},
            )
            asked, failure = True, TokenRefreshFailure.TEMPORARY

        attempted += asked
        if failure is TokenRefreshFailure.TEMPORARY:
            consecutive_failures += 1
        elif asked:
            consecutive_failures = 0
        if consecutive_failures >= _MAX_CONSECUTIVE_FAILURES:
            logger.warning("token_refresh.pass_stopped_early", extra={"consecutive_failures": consecutive_failures})
            break
    return attempted


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.token-refresh-worker", settings.log_level, protect_credentials=True)

    await rabbitmq_client.connect()
    heartbeat_task = asyncio.create_task(run_heartbeat(is_healthy=rabbitmq_client.check_connection))
    logger.info(
        "token_refresh_worker.started",
        extra={"poll_interval": settings.token_refresh_poll_interval_seconds},
    )

    try:
        while not shutdown_requested():
            # Always sleeps: a pass covers every due account, and what failed
            # or was left out must not be tried again right away.
            await run_once(settings=settings)
            await shutdown_sleep(settings.token_refresh_poll_interval_seconds)
    finally:
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await rabbitmq_client.close()
        await redis_client.close()
        await graph_client.close()
        await database.dispose()


if __name__ == "__main__":
    run_worker(run_forever)
