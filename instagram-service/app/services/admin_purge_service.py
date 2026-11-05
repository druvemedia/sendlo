"""One step of admin-service's cross-service user hard-delete saga
(Super Admin Control Plane project — see
`docs/SUPER_ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md` Part C1/H5).

Instagram accounts/workflow-executions/message-deliveries are creator-owned,
non-financial content: SERVICE DELETE, not RETENTION. Before any row is
deleted, this makes a best-effort attempt to revoke each account's Meta-side
webhook subscription — a real external side effect, not just a DB row,
per the plan's own explicit requirement ("disconnect the Instagram account
and revoke tokens first"). Best-effort: a token that's already
expired/revoked (a common state for an account slated for deletion) makes
this call fail, which must not block the actual data deletion — the
account row (and its still-encrypted, about-to-be-deleted token) is removed
regardless.

Ordering: `WorkflowExecutionStep` must be deleted before `WorkflowExecution`
(FK, no `ondelete=CASCADE`); `MessageDelivery` and `InstagramAccount` have
no ordering dependency on either. Idempotent — repeating this for a user
with nothing left is a safe no-op, required for saga step retry.
"""

import uuid

from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.message_delivery_repository import MessageDeliveryRepository
from app.repositories.workflow_execution_repository import WorkflowExecutionRepository
from app.services.graph_client import InstagramGraphClient
from sendlo_shared.cache import instagram_account_cache_key, instagram_status_cache_key
from sendlo_shared.logging import get_logger
from sendlo_shared.redis import RedisClient

logger = get_logger("instagram-service.admin_purge_service")


class AdminPurgeService:
    def __init__(
        self,
        *,
        account_repo: InstagramAccountRepository,
        execution_repo: WorkflowExecutionRepository,
        delivery_repo: MessageDeliveryRepository,
        graph_client: InstagramGraphClient,
        redis_client: RedisClient | None = None,
    ) -> None:
        self._accounts = account_repo
        self._executions = execution_repo
        self._deliveries = delivery_repo
        self._graph = graph_client
        self._redis = redis_client

    async def list_instagram_user_ids(self, user_id: uuid.UUID) -> list[str]:
        """Sendlo V1.1.3: the user's Instagram account ids (connected or
        not) — resolved by admin-service's worker BEFORE this service's
        purge, so webhook-service can delete that account's raw events."""
        return sorted({a.instagram_user_id for a in await self._accounts.list_for_user(user_id)})

    async def purge_user(self, user_id: uuid.UUID) -> dict:
        accounts = await self._accounts.list_for_user(user_id)
        revoked = 0
        unsubscribe_failed = 0
        for account in accounts:
            try:
                await self._graph.unsubscribe_account_webhooks(access_token=account.access_token)
                revoked += 1
            except Exception as exc:  # noqa: BLE001 - best-effort, must never block deletion
                unsubscribe_failed += 1
                logger.warning(
                    "admin_purge.token_revocation_failed",
                    extra={"account_id": str(account.id), "error_type": type(exc).__name__},
                )

        steps_deleted = await self._executions.delete_steps_for_user(user_id)
        executions_deleted = await self._executions.delete_for_user(user_id)
        deliveries_deleted = await self._deliveries.delete_for_user(user_id)
        accounts_deleted = await self._accounts.delete_for_user(user_id)

        # Sendlo V1.1.3: remove this service's shared Redis entries for the
        # user — the webhook routing map (per Instagram account) and the
        # capability status — so nothing resolves to a deleted account.
        # Raises if Redis is unavailable: the saga step then fails and is
        # retried, rather than reporting a clean purge with stale entries.
        cache_deleted = 0
        if self._redis is not None:
            for account in accounts:
                cache_deleted += await self._redis.client.delete(instagram_account_cache_key(account.instagram_user_id))
            cache_deleted += await self._redis.client.delete(instagram_status_cache_key(str(user_id)))

        return {
            "instagram_accounts_found": len(accounts),
            # Kept for backward compatibility; it has always counted Meta
            # webhook UNSUBSCRIBES, not token revocations (see below).
            "instagram_accounts_token_revoked": revoked,
            "webhook_unsubscribed": revoked,
            "webhook_unsubscribe_failed": unsubscribe_failed,
            # The integration (Instagram Login, graph.instagram.com) has no
            # token-revocation call in this codebase; the encrypted tokens
            # are destroyed locally with the account rows. Recorded so the
            # result never implies a provider-side revocation happened.
            "meta_token_revocation": "not_supported_by_integration",
            "instagram_accounts_deleted": accounts_deleted,
            "workflow_executions_deleted": executions_deleted,
            "workflow_execution_steps_deleted": steps_deleted,
            "message_deliveries_deleted": deliveries_deleted,
            "cache_entries_deleted": cache_deleted,
        }
