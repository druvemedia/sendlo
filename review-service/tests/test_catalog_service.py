"""Service-layer tests for `CatalogService.upsert_catalog` — the one
questionnaire-catalog write path.

Covers: create-from-scratch, publishing a new immutable version (old one
archived, exactly one PUBLISHED per set), and the validation the bulk
payload is subjected to.
"""

import uuid

import pytest
from sqlalchemy import select

from app.models.enums import QuestionKind, QuestionSetVersionStatus
from app.models.review_outbox import ReviewOutbox
from app.repositories.catalog_repository import CatalogRepository
from app.repositories.review_outbox_repository import ReviewOutboxRepository
from app.services.catalog_service import CatalogService
from sendlo_shared.exceptions import ValidationException

pytestmark = pytest.mark.asyncio

_MINIMAL = {
    "niche": {"slug": "salon", "name": "Salon"},
    "services": [
        {
            "slug": "haircut",
            "name": "Haircut",
            "position": 1,
            "question_set": {
                "name": "Haircut",
                "questions": [
                    {
                        "kind": "SINGLE_SELECT",
                        "prompt": "Result?",
                        "required": True,
                        "options": [
                            {"value": "good", "label": "Good"},
                            {"value": "bad", "label": "Bad"},
                        ],
                    },
                    {"kind": "TEXT", "prompt": "More?", "required": False},
                ],
            },
        }
    ],
}


def _svc(db):
    return CatalogService(catalog_repo=CatalogRepository(db))


async def test_bulk_upsert_emits_questionnaire_published_manual(db_session):
    svc = CatalogService(
        catalog_repo=CatalogRepository(db_session),
        outbox_repo=ReviewOutboxRepository(db_session),
    )
    await svc.upsert_catalog(niche=_MINIMAL["niche"], services=_MINIMAL["services"])

    rows = list(
        await db_session.scalars(
            select(ReviewOutbox).where(
                ReviewOutbox.event_name == "review.questionnaire_published"
            )
        )
    )
    assert len(rows) == 1
    payload = rows[0].payload
    assert payload["generated_by"] == "MANUAL"
    assert payload["business_id"] is None
    assert payload["service_slug"] == "haircut"
    assert payload["previous_version_id"] is None


async def test_upsert_creates_niche_service_and_published_version(db_session):
    result = await _svc(db_session).upsert_catalog(
        niche=_MINIMAL["niche"], services=_MINIMAL["services"]
    )
    assert result["niche"]["slug"] == "salon"
    assert result["services"][0]["slug"] == "haircut"
    assert result["services"][0]["version"] == 1
    assert result["services"][0]["question_count"] == 2

    repo = CatalogRepository(db_session)
    niche = await repo.get_niche_by_slug("salon")
    service = await repo.get_service_by_slug(niche_id=niche.id, slug="haircut")
    published = await repo.get_published_version_for_service(service.id)
    assert published.status is QuestionSetVersionStatus.PUBLISHED
    questions = await repo.list_questions_for_versions([published.id])
    assert [q.kind for q in questions] == [QuestionKind.SINGLE_SELECT, QuestionKind.TEXT]
    assert len(questions[0].options) == 2


async def test_re_upsert_publishes_v2_and_archives_v1(db_session):
    svc = _svc(db_session)
    await svc.upsert_catalog(niche=_MINIMAL["niche"], services=_MINIMAL["services"])
    repo = CatalogRepository(db_session)
    niche = await repo.get_niche_by_slug("salon")
    service = await repo.get_service_by_slug(niche_id=niche.id, slug="haircut")
    v1 = await repo.get_published_version_for_service(service.id)

    changed = {
        "niche": _MINIMAL["niche"],
        "services": [
            {
                "slug": "haircut",
                "name": "Haircut",
                "question_set": {
                    "name": "Haircut v2",
                    "questions": [{"kind": "TEXT", "prompt": "Only a text question now"}],
                },
            }
        ],
    }
    result = await svc.upsert_catalog(niche=changed["niche"], services=changed["services"])
    assert result["services"][0]["version"] == 2

    qs = await repo.get_question_set_for_service(service.id)
    published_now = await repo.get_published_version(qs.id)
    assert published_now.id != v1.id
    assert published_now.version == 2
    v1_reloaded = await repo.get_version_by_id(v1.id)
    assert v1_reloaded.status is QuestionSetVersionStatus.ARCHIVED


async def test_select_question_requires_options(db_session):
    bad = {
        "niche": {"slug": "x", "name": "X"},
        "services": [
            {
                "slug": "s",
                "name": "S",
                "question_set": {
                    "name": "S",
                    "questions": [{"kind": "SINGLE_SELECT", "prompt": "no options here"}],
                },
            }
        ],
    }
    with pytest.raises(ValidationException):
        await _svc(db_session).upsert_catalog(niche=bad["niche"], services=bad["services"])


async def test_text_question_rejects_options(db_session):
    bad = {
        "niche": {"slug": "y", "name": "Y"},
        "services": [
            {
                "slug": "s",
                "name": "S",
                "question_set": {
                    "name": "S",
                    "questions": [
                        {"kind": "TEXT", "prompt": "why options", "options": [{"value": "a", "label": "A"}]}
                    ],
                },
            }
        ],
    }
    with pytest.raises(ValidationException):
        await _svc(db_session).upsert_catalog(niche=bad["niche"], services=bad["services"])


async def test_duplicate_option_values_rejected(db_session):
    bad = {
        "niche": {"slug": "z", "name": "Z"},
        "services": [
            {
                "slug": "s",
                "name": "S",
                "question_set": {
                    "name": "S",
                    "questions": [
                        {
                            "kind": "SINGLE_SELECT",
                            "prompt": "dupes",
                            "options": [
                                {"value": "same", "label": "One"},
                                {"value": "same", "label": "Two"},
                            ],
                        }
                    ],
                },
            }
        ],
    }
    with pytest.raises(ValidationException):
        await _svc(db_session).upsert_catalog(niche=bad["niche"], services=bad["services"])
