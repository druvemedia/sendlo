"""The three real `SCHEDULED_CHECK` handlers (plan §1.2/§7, Gate 6) —
"subscription expiring soon," "usage threshold reached," and "Instagram
token expiring soon." All three genuinely require polling: none of them
has a real domain event marking "this is about to happen" (only after-
the-fact events like `subscription.expired`/`instagram_status.changed`
already exist, and those are handled by the EVENT half of the rules
engine, not this one).

Per the Gate 6 audit, `workflow_paused`/`workflow_limit_reached` were
investigated and confirmed to have NO backing state anywhere in the
codebase — not implemented here, and not stubbed out as a fourth handler,
per explicit instruction not to invent product states.

Each handler calls exactly ONE peer-service HTTP endpoint (built
alongside this gate — see `docs/NOTIFICATION_PLATFORM_IMPLEMENTATION_
PLAN.md` §15 step 6's status block for the "genuinely requires a new
read-only endpoint vs. already existed" classification per check) that
does its own batched, single-query lookup server-side — this module never
loops over individual users making N per-user calls.

`ScheduledCheckHit.dedup_key` is deliberately keyed to the STABLE identity
of the condition's underlying period/cycle (a subscription's specific
`current_period_end`, a usage period's `period_start`, a token's specific
`token_expires_at`), not to "today's date" — this is a considered
refinement of the plan's own earlier per-day-key sketch (§7): Gate 6's
explicit requirement is "the same user must not receive duplicate warnings
for the same condition/window," which per-window (not per-day) keying
satisfies exactly. A user is notified once per cycle; a NEW cycle (a
renewal, a fresh billing period, a token actually refreshed and re-nearing
expiry later) is a fresh opportunity to notify, since the key changes.
"""

import uuid
from dataclasses import dataclass

from app.clients.instagram_service_client import InstagramServiceClient
from app.clients.payment_service_client import PaymentServiceClient
from app.clients.usage_service_client import UsageServiceClient
from app.core.config import Settings
from sendlo_shared.logging import get_logger

logger = get_logger("notification-service.scheduled_checks")

SUBSCRIPTION_EXPIRING_SOON = "subscription_expiring_soon"
USAGE_THRESHOLD_REACHED = "usage_threshold_reached"
INSTAGRAM_TOKEN_EXPIRING_SOON = "instagram_token_expiring_soon"


@dataclass(frozen=True)
class ScheduledCheckHit:
    user_id: uuid.UUID
    dedup_key: str
    variables: dict


class ScheduledCheckService:
    def __init__(
        self,
        *,
        settings: Settings,
        payment_client: PaymentServiceClient,
        usage_client: UsageServiceClient,
        instagram_client: InstagramServiceClient,
    ) -> None:
        self._settings = settings
        self._payment = payment_client
        self._usage = usage_client
        self._instagram = instagram_client

    async def check_subscription_expiring_soon(self) -> list[ScheduledCheckHit]:
        rows = await self._payment.list_subscriptions_expiring_soon(
            within_days=self._settings.subscription_expiring_soon_window_days
        )
        hits = []
        for row in rows:
            user_id = row.get("user_id")
            subscription_id = row.get("id")
            current_period_end = row.get("current_period_end")
            if not user_id or not subscription_id or not current_period_end:
                continue
            hits.append(
                ScheduledCheckHit(
                    user_id=uuid.UUID(user_id),
                    dedup_key=f"{SUBSCRIPTION_EXPIRING_SOON}:{subscription_id}:{current_period_end}",
                    variables={
                        "status": row.get("status", ""),
                        "current_period_end": current_period_end,
                        "plan_id": row.get("plan_id", ""),
                    },
                )
            )
        return hits

    async def check_usage_threshold_reached(self) -> list[ScheduledCheckHit]:
        rows = await self._usage.list_usage_threshold_hits(threshold_percent=self._settings.usage_threshold_percent)
        hits = []
        for row in rows:
            user_id = row.get("user_id")
            metric = row.get("metric")
            period_start = row.get("period_start")
            if not user_id or not metric or not period_start:
                continue
            hits.append(
                ScheduledCheckHit(
                    user_id=uuid.UUID(user_id),
                    dedup_key=f"{USAGE_THRESHOLD_REACHED}:{user_id}:{metric}:{period_start}",
                    variables={
                        "metric": metric,
                        "used": str(row.get("used", "")),
                        "limit": str(row.get("limit", "")),
                        "percent": f"{row.get('percent', 0):.0f}",
                    },
                )
            )
        return hits

    async def check_instagram_token_expiring_soon(self) -> list[ScheduledCheckHit]:
        rows = await self._instagram.list_accounts_token_expiring_soon(
            within_days=self._settings.instagram_token_expiring_soon_window_days
        )
        hits = []
        for row in rows:
            user_id = row.get("user_id")
            account_id = row.get("id")
            token_expires_at = row.get("token_expires_at")
            if not user_id or not account_id or not token_expires_at:
                continue
            hits.append(
                ScheduledCheckHit(
                    user_id=uuid.UUID(user_id),
                    dedup_key=f"{INSTAGRAM_TOKEN_EXPIRING_SOON}:{account_id}:{token_expires_at}",
                    variables={
                        "username": row.get("username") or "",
                        "token_expires_at": token_expires_at,
                    },
                )
            )
        return hits

    async def run_all(self, rules_engine) -> dict[str, int]:
        """Runs every check and hands its hits to the SAME rules-engine
        pipeline the EVENT path already uses (`handle_scheduled_check`) —
        one unified `notification_deliveries` pipeline, three entry
        points, per plan §7. Returns `{check_name: hits_processed}` for
        the poller's own tick log."""
        results: dict[str, int] = {}
        for check_name, handler in (
            (SUBSCRIPTION_EXPIRING_SOON, self.check_subscription_expiring_soon),
            (USAGE_THRESHOLD_REACHED, self.check_usage_threshold_reached),
            (INSTAGRAM_TOKEN_EXPIRING_SOON, self.check_instagram_token_expiring_soon),
        ):
            try:
                hits = await handler()
            except Exception:
                logger.exception("scheduled_checks.check_failed", extra={"check_name": check_name})
                continue
            count = await rules_engine.handle_scheduled_check(check_name=check_name, hits=hits)
            results[check_name] = count
        return results
