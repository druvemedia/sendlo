"""Sample Review Collector data for the store review account, so Apple and
Google reviewers see a working business instead of empty screens.

    # dry run (default): says what it would do, changes nothing
    docker compose exec review-service python -m app.scripts.seed_store_review_demo --user-id <id>
    # create it
    docker compose exec review-service python -m app.scripts.seed_store_review_demo --user-id <id> --apply

`--user-id` is the id printed by auth-service's
`app.scripts.provision_store_review_account`, i.e. STORE_REVIEW_DEMO_USER_ID.
review-service cannot see auth accounts, so check the id against that
output: this script writes to whichever account it is given.

What it creates, through the same services the owner console uses, owned by
that user only: one business, labelled as sample data; one location; two
active QR campaigns; the catalog services of the business's niche, when the
catalog has been seeded (`app.scripts.seed_questionnaire`); and the
business's AI-writing context.

What it deliberately does not create: Google review links (no Google
connection exists), customer ratings, reviews or private feedback (those
only come from real customers scanning a QR). The inbox and analytics
therefore start empty, which is what a new business sees.

Idempotent: if the account already owns a business with the sample name,
nothing is changed.
"""

import argparse
import asyncio
import sys
import uuid
from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.session import database
from app.models.enums import CampaignType
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.business_repository import BusinessRepository
from app.repositories.business_service_repository import BusinessServiceRepository
from app.repositories.campaign_repository import CampaignRepository
from app.repositories.catalog_repository import CatalogRepository
from app.repositories.location_repository import LocationRepository
from app.schemas.business_context import BusinessContextContent
from app.services.business_context_service import BusinessContextService
from app.services.business_service import BusinessService
from app.services.business_service_offering_service import BusinessServiceOfferingService
from app.services.campaign_service import CampaignService
from app.services.location_service import LocationService
from sendlo_shared.logging import configure_logging

NICHE_SLUG = "beauty-salon"
BUSINESS = {
    "name": "Glow Studio (Sample)",
    "description": (
        "Sample business in the Sendlo demo account, used to show the Review Collector. "
        "It is not a real salon."
    ),
}
LOCATION = {"name": "Main branch (sample)", "area_served": "Bengaluru"}
CAMPAIGNS = (
    ("Front desk QR", CampaignType.RECEPTION),
    ("Billing counter QR", CampaignType.BILLING),
)
CONTEXT = BusinessContextContent(
    brand_tone="Warm, friendly and professional",
    language="en",
    areas_served=["Bengaluru"],
    emphasize=["Friendly staff", "Clean and hygienic studio", "On-time appointments"],
    avoid=["Prices", "Discounts", "Competitor names"],
    review_writing_preferences="Short, natural reviews in the customer's own words.",
).model_dump(exclude_none=True)


@dataclass
class Outcome:
    action: str  # "would_create" | "created" | "exists"
    created: list[str] = field(default_factory=list)


async def seed(session: AsyncSession, *, user_id: uuid.UUID, apply: bool) -> Outcome:
    businesses = BusinessRepository(session)
    catalog = CatalogRepository(session)
    if any(b.name == BUSINESS["name"] for b in await businesses.list_for_user(user_id=user_id)):
        return Outcome("exists")
    if not apply:
        return Outcome("would_create")

    created: list[str] = []
    niche = await catalog.get_niche_by_slug(NICHE_SLUG)
    niche_id = niche.id if niche is not None and niche.is_active else None
    business = await BusinessService(business_repo=businesses, catalog_repo=catalog).create(
        user_id=user_id, niche="Beauty Salon", niche_id=niche_id, **BUSINESS
    )
    created.append("business")

    location = await LocationService(business_repo=businesses, location_repo=LocationRepository(session)).create(
        user_id=user_id, business_id=business.id, **LOCATION
    )
    created.append("location")

    campaigns = CampaignService(
        settings=get_settings(),
        business_repo=businesses,
        location_repo=LocationRepository(session),
        campaign_repo=CampaignRepository(session),
    )
    for name, campaign_type in CAMPAIGNS:
        await campaigns.create(user_id=user_id, location_id=location.id, name=name, campaign_type=campaign_type)
        created.append(f"campaign: {name}")

    if niche_id is not None:
        services = await catalog.list_services_for_niche(niche_id, active_only=True)
        if services:
            await BusinessServiceOfferingService(
                business_repo=businesses, catalog_repo=catalog, offering_repo=BusinessServiceRepository(session)
            ).set_enabled(user_id=user_id, business_id=business.id, enabled_service_ids=[s.id for s in services])
            created.append(f"{len(services)} offered services")

    await BusinessContextService(
        business_repo=businesses, context_repo=BusinessContextRepository(session)
    ).create_owner_version(user_id=user_id, business_id=business.id, content=CONTEXT)
    created.append("AI-writing context")
    return Outcome("created", created)


async def run(*, user_id: uuid.UUID, apply: bool) -> Outcome:
    try:
        async with database.session_scope() as session:
            return await seed(session, user_id=user_id, apply=apply)
    finally:
        await database.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sample Review Collector data for the store review account.")
    parser.add_argument("--user-id", required=True, type=uuid.UUID, help="STORE_REVIEW_DEMO_USER_ID")
    parser.add_argument("--apply", action="store_true", help="Create the data. Without it, nothing changes.")
    args = parser.parse_args(argv)

    configure_logging("review-service.seed_store_review_demo", "WARNING", protect_credentials=True)
    outcome = asyncio.run(run(user_id=args.user_id, apply=args.apply))
    messages = {
        "exists": "The sample business already exists for this account. Nothing changed.",
        "would_create": "Would create the sample business. Run again with --apply.",
        "created": "Created: " + ", ".join(outcome.created),
    }
    print(f"{outcome.action}: {messages[outcome.action]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
