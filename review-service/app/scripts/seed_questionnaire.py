"""Seed the questionnaire catalog with a realistic starter niche.

    docker compose exec review-service python -m app.scripts.seed_questionnaire

Idempotent: if the `beauty-salon` niche already has a published
questionnaire for every seeded service, it does nothing. Otherwise it calls
`CatalogService.upsert_catalog` (the same path the `/internal/*` admin
endpoint uses), which publishes a fresh immutable version per service.

This is *initial configuration data*, not application logic — the fact that
"Haircut" and "Hair Colour" ask different questions comes entirely from
these rows, never from a Python `if service == ...` branch.
"""

import asyncio

from app.db.session import database
from app.repositories.catalog_repository import CatalogRepository
from app.services.catalog_service import CatalogService
from sendlo_shared.logging import configure_logging, get_logger

logger = get_logger("review-service.seed_questionnaire")

BEAUTY_SALON = {
    "niche": {"slug": "beauty-salon", "name": "Beauty Salon"},
    "services": [
        {
            "slug": "haircut",
            "name": "Haircut",
            "description": "Cut, restyle, trim and finish",
            "position": 1,
            "question_set": {
                "name": "Haircut questionnaire",
                "questions": [
                    {
                        "kind": "SINGLE_SELECT",
                        "prompt": "How did you feel about the final result?",
                        "position": 1,
                        "required": True,
                        "options": [
                            {"value": "loved_it", "label": "Loved it", "position": 1},
                            {"value": "good", "label": "It was good", "position": 2},
                            {"value": "okay", "label": "It was okay", "position": 3},
                            {"value": "not_what_i_wanted", "label": "Not what I wanted", "position": 4},
                        ],
                    },
                    {
                        "kind": "MULTI_SELECT",
                        "prompt": "What did you like most about the haircut?",
                        "position": 2,
                        "required": False,
                        "options": [
                            {"value": "style", "label": "The style", "position": 1},
                            {"value": "precision", "label": "The precision", "position": 2},
                            {"value": "consultation", "label": "The consultation", "position": 3},
                            {"value": "finish", "label": "The finish / blow-dry", "position": 4},
                            {"value": "stylist", "label": "The stylist", "position": 5},
                        ],
                    },
                    {
                        "kind": "TEXT",
                        "prompt": "Anything else you'd like to add, in your own words?",
                        "position": 3,
                        "required": False,
                        "max_length": 1500,
                    },
                ],
            },
        },
        {
            "slug": "hair-colour",
            "name": "Hair Colour",
            "description": "Full colour, highlights, balayage, toners",
            "position": 2,
            "question_set": {
                "name": "Hair colour questionnaire",
                "questions": [
                    {
                        "kind": "SINGLE_SELECT",
                        "prompt": "What colour service did you have?",
                        "position": 1,
                        "required": True,
                        "options": [
                            {"value": "full_colour", "label": "Full colour", "position": 1},
                            {"value": "highlights_balayage", "label": "Highlights / Balayage", "position": 2},
                            {"value": "root_touch_up", "label": "Root touch-up", "position": 3},
                            {"value": "toner_gloss", "label": "Toner / Gloss", "position": 4},
                            {"value": "colour_correction", "label": "Colour correction", "position": 5},
                        ],
                    },
                    {
                        "kind": "SINGLE_SELECT",
                        "prompt": "How did you feel about the final colour?",
                        "position": 2,
                        "required": True,
                        "options": [
                            {"value": "exactly", "label": "Exactly what I wanted", "position": 1},
                            {"value": "close", "label": "Close to what I wanted", "position": 2},
                            {"value": "not_quite", "label": "Not quite right", "position": 3},
                        ],
                    },
                    {
                        "kind": "MULTI_SELECT",
                        "prompt": "What stood out about the result?",
                        "position": 3,
                        "required": False,
                        "options": [
                            {"value": "colour_match", "label": "The colour match", "position": 1},
                            {"value": "evenness", "label": "How even it was", "position": 2},
                            {"value": "condition", "label": "The condition of my hair afterwards", "position": 3},
                            {"value": "upkeep_advice", "label": "The advice on upkeep", "position": 4},
                        ],
                    },
                    {
                        "kind": "TEXT",
                        "prompt": "Tell us more in your own words",
                        "position": 4,
                        "required": False,
                        "max_length": 1500,
                    },
                ],
            },
        },
        {
            "slug": "nails",
            "name": "Nails",
            "description": "Manicure, pedicure, gel, extensions, nail art",
            "position": 3,
            "question_set": {
                "name": "Nails questionnaire",
                "questions": [
                    {
                        "kind": "SINGLE_SELECT",
                        "prompt": "Which nail service did you choose?",
                        "position": 1,
                        "required": True,
                        "options": [
                            {"value": "manicure", "label": "Manicure", "position": 1},
                            {"value": "pedicure", "label": "Pedicure", "position": 2},
                            {"value": "gel_shellac", "label": "Gel / Shellac", "position": 3},
                            {"value": "acrylic_extensions", "label": "Acrylic / Extensions", "position": 4},
                            {"value": "nail_art", "label": "Nail art", "position": 5},
                        ],
                    },
                    {
                        "kind": "SINGLE_SELECT",
                        "prompt": "How happy are you with the shape?",
                        "position": 2,
                        "required": False,
                        "options": [
                            {"value": "very_happy", "label": "Very happy", "position": 1},
                            {"value": "happy", "label": "Happy", "position": 2},
                            {"value": "could_be_better", "label": "Could be better", "position": 3},
                        ],
                    },
                    {
                        "kind": "SINGLE_SELECT",
                        "prompt": "How happy are you with the colour / design?",
                        "position": 3,
                        "required": False,
                        "options": [
                            {"value": "very_happy", "label": "Very happy", "position": 1},
                            {"value": "happy", "label": "Happy", "position": 2},
                            {"value": "could_be_better", "label": "Could be better", "position": 3},
                        ],
                    },
                    {
                        "kind": "TEXT",
                        "prompt": "Anything else you'd like the salon to know?",
                        "position": 4,
                        "required": False,
                        "max_length": 1500,
                    },
                ],
            },
        },
    ],
}


async def _already_seeded(session) -> bool:
    repo = CatalogRepository(session)
    niche = await repo.get_niche_by_slug(BEAUTY_SALON["niche"]["slug"])
    if niche is None:
        return False
    for svc in BEAUTY_SALON["services"]:
        service = await repo.get_service_by_slug(niche_id=niche.id, slug=svc["slug"])
        if service is None:
            return False
        if await repo.get_published_version_for_service(service.id) is None:
            return False
    return True


async def seed() -> None:
    try:
        async with database.session_scope() as session:
            if await _already_seeded(session):
                logger.info("seed_questionnaire.skipped", extra={"reason": "already seeded"})
                return
            result = await CatalogService(catalog_repo=CatalogRepository(session)).upsert_catalog(
                niche=BEAUTY_SALON["niche"], services=BEAUTY_SALON["services"]
            )
            logger.info(
                "seed_questionnaire.done",
                extra={"niche": result["niche"]["slug"], "services": len(result["services"])},
            )
    finally:
        await database.dispose()


def main() -> None:
    configure_logging("review-service.seed_questionnaire", "INFO", protect_credentials=True)
    asyncio.run(seed())


if __name__ == "__main__":
    main()
