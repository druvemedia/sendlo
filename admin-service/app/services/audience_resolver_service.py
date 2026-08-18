"""Manual-campaign audience resolution (Notification Platform project,
Gate 7). Lives in admin-service — not notification-service — because
admin-service is the ONLY service already holding the cross-service
credentials (`get_admin_service_caller`) needed to query payment-service/
usage-service/instagram-service's audience-relevant data; giving
notification-service its own copy of that access would duplicate a broker
role admin-service already has, not add a new capability.

`segment_filter` vocabulary (AND-combined across whichever keys are
present):
  - `user_ids`: list[str] — explicit selection. Exclusive: if present, no
    other key is consulted at all (this is the "select individual/
    multiple users" case, not a segment).
  - `plan_id` / `subscription_status`: payment-service's own `GET
    /internal/subscriptions` (both filters on the SAME call — no separate
    round trip per filter).
  - `instagram_connected`: bool — instagram-service's existing `GET
    /internal/instagram-accounts?connected=`.
  - `usage_metric` (+ optional `usage_threshold_percent`, default 80.0):
    usage-service's Gate 6 `GET /internal/usage/threshold-check` (checks
    every usage-type metric server-side; filtered to the one requested
    metric here, client-side — no new usage-service query param needed
    for that).

At least one key must be present — a completely filterless "broadcast to
literally every user" is deliberately NOT supported by this gate (see the
plan doc's Gate 7 status note): resolving "everyone" would need a new,
unbounded "list every user" capability nothing in this codebase exposes
today, and every real use case this gate was asked to support (individual/
multiple users, plan, subscription status, Instagram connection, usage)
already has a concrete starting set from an existing endpoint.

Each source filter is ONE paginated sweep (looped, not one call per user)
capped at `_MAX_PAGES` pages as a defensive bound — never expected to bind
at this product's current scale, matching `SubscriptionRepository.list_
expiring_within`'s own defensive-cap reasoning.
"""

import uuid

from app.clients.auth_service_client import AuthServiceClient
from app.clients.instagram_service_client import InstagramServiceClient
from app.clients.payment_service_client import PaymentServiceClient
from app.clients.usage_service_client import UsageServiceClient
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.logging import get_logger

logger = get_logger("admin-service.audience_resolver_service")

_PAGE_SIZE = 100  # the max `page_size` every source list route accepts (`le=100`)
_MAX_PAGES = 100


class AudienceResolverService:
    def __init__(
        self,
        *,
        auth_client: AuthServiceClient,
        payment_client: PaymentServiceClient,
        instagram_client: InstagramServiceClient,
        usage_client: UsageServiceClient,
    ) -> None:
        self._auth = auth_client
        self._payment = payment_client
        self._instagram = instagram_client
        self._usage = usage_client

    async def resolve(self, *, admin_id: uuid.UUID, segment_filter: dict) -> set[str]:
        if segment_filter.get("user_ids"):
            return {str(uid) for uid in segment_filter["user_ids"]}

        candidate_sets: list[set[str]] = []

        if segment_filter.get("plan_id") or segment_filter.get("subscription_status"):
            rows = await self._list_all(
                lambda page: self._payment.list_subscriptions(
                    admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), page=page, page_size=_PAGE_SIZE,
                    status=segment_filter.get("subscription_status"), plan_id=segment_filter.get("plan_id"),
                )
            )
            candidate_sets.append({row["user_id"] for row in rows})

        if "instagram_connected" in segment_filter:
            rows = await self._list_all(
                lambda page: self._instagram.list_accounts(
                    admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), page=page, page_size=_PAGE_SIZE,
                    connected=segment_filter["instagram_connected"],
                )
            )
            candidate_sets.append({row["user_id"] for row in rows})

        if segment_filter.get("usage_metric"):
            response = await self._usage.list_usage_threshold_hits(
                admin_user_id=str(admin_id), action_id=str(uuid.uuid4()),
                threshold_percent=segment_filter.get("usage_threshold_percent", 80.0),
            )
            hits = response.get("data") or []
            metric = segment_filter["usage_metric"]
            candidate_sets.append({hit["user_id"] for hit in hits if hit["metric"] == metric})

        if not candidate_sets:
            raise ValidationException(
                "segment_filter must specify 'user_ids', or at least one of 'plan_id'/'subscription_status'/"
                "'instagram_connected'/'usage_metric' — a filterless broadcast to every user is not supported"
            )

        resolved = candidate_sets[0]
        for candidate_set in candidate_sets[1:]:
            resolved &= candidate_set
        return resolved

    async def _list_all(self, fetch_page) -> list[dict]:
        rows: list[dict] = []
        for page in range(1, _MAX_PAGES + 1):
            response = await fetch_page(page)
            page_rows = response.get("data") or []
            if not page_rows:
                break
            rows.extend(page_rows)
            total = (response.get("metadata") or {}).get("total")
            if total is not None and len(rows) >= total:
                break
        else:
            logger.warning("audience_resolver_service.max_pages_reached", extra={"max_pages": _MAX_PAGES})
        return rows
