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
from sendlo_shared.logging import get_logger

logger = get_logger("instagram-service.admin_purge_service")


class AdminPurgeService:
    def __init__(
        self,
        *,
        account_repo: InstagramAccountRepository,
        execution_repo: WorkflowExecutionRepository,
        delivery_repo: MessageDeliveryRepository,
        graph_client: InstagramGraphClient,
    ) -> None:
        self._accounts = account_repo
        self._executions = execution_repo
        self._deliveries = delivery_repo
        self._graph = graph_client

    async def purge_user(self, user_id: uuid.UUID) -> dict[str, int]:
        accounts = await self._accounts.list_for_user(user_id)
        revoked = 0
        for account in accounts:
            try:
                await self._graph.unsubscribe_account_webhooks(access_token=account.access_token)
                revoked += 1
            except Exception as exc:  # noqa: BLE001 - best-effort, must never block deletion
                logger.warning(
                    "admin_purge.token_revocation_failed",
                    extra={"account_id": str(account.id), "error": str(exc)},
                )

        steps_deleted = await self._executions.delete_steps_for_user(user_id)
        executions_deleted = await self._executions.delete_for_user(user_id)
        deliveries_deleted = await self._deliveries.delete_for_user(user_id)
        accounts_deleted = await self._accounts.delete_for_user(user_id)

        return {
            "instagram_accounts_found": len(accounts),
            "instagram_accounts_token_revoked": revoked,
            "instagram_accounts_deleted": accounts_deleted,
            "workflow_executions_deleted": executions_deleted,
            "workflow_execution_steps_deleted": steps_deleted,
            "message_deliveries_deleted": deliveries_deleted,
        }
