"""Shared RC-8 (combined questionnaire) test seeding helpers.

Deliberately separate from `_rc2_helpers.py`: RC-2's `seed_beauty_salon`
niche is used as the "existing, not-yet-migrated" fixture across a large
number of other test files precisely because it has no niche-level
combined `QuestionSet` — it must keep exercising the legacy per-service
fallback untouched. These helpers build *new*, generic niches that DO
have a combined set configured, to exercise the RC-8 path in isolation.
"""

import uuid

from app.models.enums import QuestionKind, QuestionSetVersionStatus
from app.repositories.catalog_repository import CatalogRepository
from app.services.questionnaire_draft_service import _COMBINED_Q4_PROMPT
from sendlo_shared.utils import utcnow


async def seed_niche_with_combined_questionnaire(
    db,
    *,
    niche_slug: str,
    niche_name: str,
    service_slugs: list[str],
    question_prompt: str = "What did you like most?",
):
    """A niche with N services and ONE published, niche-scoped (global,
    business_id=NULL) combined QuestionSet — RC-9: exactly 4 questions
    (Q1 uses `question_prompt`, Q2/Q3 are generic fillers, Q4 is the real
    fixed closing question — imported from the service module rather than
    a second hardcoded literal, so this fixture can never silently drift
    from what `QuestionnaireDraftService` actually enforces). Returns
    (niche, {slug: service}, version)."""
    repo = CatalogRepository(db)
    niche = await repo.create_niche(slug=niche_slug, name=niche_name)
    services = {
        slug: await repo.create_service(
            niche_id=niche.id, slug=slug, name=slug.replace("-", " ").title(), description=None, position=i
        )
        for i, slug in enumerate(service_slugs)
    }

    qs = await repo.create_question_set(niche_id=niche.id, name=f"{niche_name} — combined", business_id=None)
    version = await repo.create_version(
        question_set_id=qs.id, version=1, status=QuestionSetVersionStatus.PUBLISHED
    )
    version.published_at = utcnow()
    questions = [
        (question_prompt, True),
        ("How was your experience with our staff or team?", True),
        ("How would you describe your overall experience?", True),
        (_COMBINED_Q4_PROMPT, False),
    ]
    for position, (prompt, required) in enumerate(questions):
        await repo.create_question(
            question_set_version_id=version.id,
            kind=QuestionKind.TEXT,
            prompt=prompt,
            position=position,
            is_required=required,
            max_length=None,
        )
    return niche, services, version


async def seed_niche_without_any_questionnaire(db, *, niche_slug: str, niche_name: str, service_slugs: list[str]):
    """A niche with N active services but NO question set at all — neither
    combined nor per-service. Models a brand-new niche a Super Admin has
    only half-configured. Returns (niche, {slug: service})."""
    repo = CatalogRepository(db)
    niche = await repo.create_niche(slug=niche_slug, name=niche_name)
    services = {
        slug: await repo.create_service(
            niche_id=niche.id, slug=slug, name=slug.replace("-", " ").title(), description=None, position=i
        )
        for i, slug in enumerate(service_slugs)
    }
    return niche, services


def unique_slug(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"
