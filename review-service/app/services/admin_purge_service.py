"""review-service's two steps in admin-service's account-deletion saga
(Sendlo V1.1, product decision D6 of 2026-11-06).

D6 (product owner): **account deletion removes the account and its access;
it does NOT delete historical data.** Reviews collected through Sendlo,
customer feedback, customer review records, business records, business
context and AI-generation records stay on the server. The deleted person and
any account later registered with the same email or phone get no access to
them.

How access is removed, given review-service's ownership model (verified):
every owner-facing read and write is scoped by `Business.user_id ==` the
caller's JWT `sub` (`BusinessRepository.get_owned/list_for_user`). There is
no sharing, team or workspace relationship, and no lookup by email, phone or
Google identity. auth-service's final saga step deletes the identity, so no
JWT for that UUID can be issued again, and a re-registered account always
gets a NEW UUID. So the retained rows, still keyed by the old UUID, are
reachable by nobody on the owner side. Super Admin access is unchanged: the
existing `/internal/review/*` routes and their permissions.

Step `review-service` (`stop_collection`, idempotent):
  deactivates every business, location and campaign of the user. The public
  collector refuses inactive campaigns (`campaign_resolver.py`), so no new
  customer data is collected for a deleted account. Nothing is deleted:
  images, logos, context versions and AI generation attempts are retained.

Step `review-service:historical-retention` (`record_retention`, idempotent):
  verifies that collection is stopped (no active business, location or
  campaign left, otherwise 409 and the saga retries), counts every retained
  table, and returns the retention record that admin-service stores as the
  step result. The retention PERIOD is legal decision D1 and is reported as
  open, never invented.

Logs counts only, never names, URLs, keys or text.
"""

import uuid

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.business import Business
from app.models.campaign import Campaign
from app.models.location import Location
from sendlo_shared.exceptions import ConflictException
from sendlo_shared.logging import get_logger

logger = get_logger("review-service.account_deletion")

D6_DECISION = (
    "Product decision D6 (2026-11-06): account deletion removes the account and its access; historical review, "
    "customer and business records are retained and are not reassigned to any other account"
)
D1_RETENTION_PERIOD = "open — pending legal decision D1 (no period has been set)"

#: Owner-authored content, retained (counted by business_id).
_OWNER_TABLES = ("business_context_versions", "questionnaire_generation_attempts", "business_services")
#: Customer data, retained (counted by business_id, or by campaign_id where the table has no business_id).
_CUSTOMER_TABLES = ("review_sessions", "private_feedback", "review_collections", "generated_reviews", "review_handoffs")


class AdminPurgeService:
    """Kept under its V1.1.3 name for wiring stability. Nothing in it deletes."""

    def __init__(self, *, session: AsyncSession) -> None:
        self._session = session

    async def _business_ids(self, user_id: uuid.UUID) -> list[uuid.UUID]:
        return list(await self._session.scalars(select(Business.id).where(Business.user_id == user_id)))

    async def _count(self, table: str, business_ids: list[uuid.UUID]) -> int:
        model = Business.metadata.tables[f"{Business.metadata.schema}.{table}"]
        if "business_id" in model.c:
            stmt = select(func.count()).select_from(model).where(model.c.business_id.in_(business_ids))
        else:
            campaign_ids = select(Campaign.id).where(
                Campaign.location_id.in_(select(Location.id).where(Location.business_id.in_(business_ids)))
            )
            stmt = select(func.count()).select_from(model).where(model.c.campaign_id.in_(campaign_ids))
        return int(await self._session.scalar(stmt) or 0)

    async def _active_counts(self, business_ids: list[uuid.UUID]) -> dict[str, int]:
        location_ids = select(Location.id).where(Location.business_id.in_(business_ids))
        return {
            "businesses": int(await self._session.scalar(
                select(func.count()).select_from(Business).where(Business.id.in_(business_ids), Business.is_active)
            ) or 0),
            "locations": int(await self._session.scalar(
                select(func.count()).select_from(Location).where(Location.business_id.in_(business_ids), Location.is_active)
            ) or 0),
            "campaigns": int(await self._session.scalar(
                select(func.count()).select_from(Campaign).where(Campaign.location_id.in_(location_ids), Campaign.is_active)
            ) or 0),
        }

    async def stop_collection(self, user_id: uuid.UUID) -> dict:
        business_ids = await self._business_ids(user_id)
        if not business_ids:
            return {"businesses_found": 0, "collection_stopped": True, "deleted": {}}
        location_ids = select(Location.id).where(Location.business_id.in_(business_ids))
        campaigns = await self._session.execute(
            update(Campaign).where(Campaign.location_id.in_(location_ids), Campaign.is_active).values(is_active=False)
        )
        locations = await self._session.execute(
            update(Location).where(Location.business_id.in_(business_ids), Location.is_active).values(is_active=False)
        )
        businesses = await self._session.execute(
            update(Business).where(Business.id.in_(business_ids), Business.is_active).values(is_active=False)
        )
        await self._session.flush()
        owner_retained = {t: await self._count(t, business_ids) for t in _OWNER_TABLES}
        owner_retained["business_images"] = int(await self._session.scalar(
            select(func.count()).select_from(Business).where(
                Business.id.in_(business_ids),
                (Business.logo_url.is_not(None)) | (Business.welcome_image_url.is_not(None)),
            )
        ) or 0)
        result = {
            "businesses_found": len(business_ids),
            "collection_stopped": True,
            "deactivated_now": {
                "businesses": businesses.rowcount or 0,
                "locations": locations.rowcount or 0,
                "campaigns": campaigns.rowcount or 0,
            },
            "deleted": {},
            "retained": {"counts": owner_retained, "reason": D6_DECISION, "retention_period": D1_RETENTION_PERIOD},
        }
        logger.info("review.collection_stopped", extra={"businesses": len(business_ids)})
        return result

    async def record_retention(self, user_id: uuid.UUID) -> dict:
        business_ids = await self._business_ids(user_id)
        if not business_ids:
            return {"businesses_found": 0, "retained": {"counts": {}}, "access": {"collection_active": False},
                    "decision": D6_DECISION, "retention_period": D1_RETENTION_PERIOD}
        active = await self._active_counts(business_ids)
        if any(active.values()):
            # Never record retention while the deleted account's collection is still live.
            raise ConflictException("Review collection is still active for this user; stop-collection step must finish first")
        location_ids = select(Location.id).where(Location.business_id.in_(business_ids))
        counts = {
            "businesses": len(business_ids),
            "locations": int(await self._session.scalar(
                select(func.count()).select_from(Location).where(Location.business_id.in_(business_ids))
            ) or 0),
            "campaigns": int(await self._session.scalar(
                select(func.count()).select_from(Campaign).where(Campaign.location_id.in_(location_ids))
            ) or 0),
        }
        for table in _CUSTOMER_TABLES:
            counts[table] = await self._count(table, business_ids)
        result = {
            "businesses_found": len(business_ids),
            "retained": {"counts": counts},
            "deleted": {},
            "access": {
                "collection_active": False,
                "owner_scope": "Business.user_id of the deleted identity; never reassigned",
                "independent_access": "none — single-owner model (no sharing/teams); Super Admin per existing permissions",
            },
            "decision": D6_DECISION,
            "retention_period": D1_RETENTION_PERIOD,
        }
        logger.info("review.historical_retention_recorded", extra={"businesses": len(business_ids)})
        return result
