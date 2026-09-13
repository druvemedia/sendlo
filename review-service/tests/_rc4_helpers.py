"""Shared RC-4 test helpers (rollback `db_session` scope).

Builds on the RC-3 helpers: drive a GOOGLE session all the way to
`REVIEW_COLLECTED`, then construct a `ReviewGenerationService` with an
injectable fake `ReviewGenerator`.
"""

import asyncio

from app.core.config import get_settings
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.business_repository import BusinessRepository
from app.repositories.campaign_repository import CampaignRepository
from app.repositories.catalog_repository import CatalogRepository
from app.repositories.generated_review_repository import GeneratedReviewRepository
from app.repositories.location_repository import LocationRepository
from app.repositories.private_feedback_repository import PrivateFeedbackRepository
from app.repositories.review_collection_repository import ReviewCollectionRepository
from app.repositories.review_outbox_repository import ReviewOutboxRepository
from app.repositories.review_session_repository import ReviewSessionRepository
from app.repositories.session_questionnaire_repository import SessionQuestionnaireRepository
from app.services.ai.input import ReviewGenerationInput, ReviewGenerationResult
from app.services.completion_service import CompletionService
from app.services.review_generation_service import ReviewGenerationService
from sendlo_shared.redis import RedisClient
from tests._rc3_helpers import drive_to_questionnaire_completed

_DEFAULT_WORDS = (
    "Rohan gave me a fantastic haircut and the colour came out exactly like the "
    "reference photo I brought in. The salon felt calm and unhurried and the whole "
    "team was friendly from the moment I walked in."
)


async def drive_to_review_collected(
    db, campaign, *, service_ids, rating: int = 5, words: str = _DEFAULT_WORDS
):
    session = await drive_to_questionnaire_completed(
        db, campaign, service_ids=service_ids, rating=rating
    )
    completion = CompletionService(
        settings=get_settings(),
        session=db,
        campaign_repo=CampaignRepository(db),
        location_repo=LocationRepository(db),
        business_repo=BusinessRepository(db),
        session_repo=ReviewSessionRepository(db),
        outbox_repo=ReviewOutboxRepository(db),
        session_q_repo=SessionQuestionnaireRepository(db),
        catalog_repo=CatalogRepository(db),
        private_feedback_repo=PrivateFeedbackRepository(db),
        review_collection_repo=ReviewCollectionRepository(db),
    )
    await completion.submit_words(
        campaign.public_token, session_token=session.session_token, text=words
    )
    await db.refresh(session)
    return session


def make_service(db, *, generator, redis=None, settings=None) -> ReviewGenerationService:
    # A FRESH RedisClient per service (never the app's shared singleton) so
    # service-layer tests, which run on the pytest-asyncio loop, never
    # poison the connection pool the TestClient-based API tests rely on.
    return ReviewGenerationService(
        settings=settings or get_settings(),
        session=db,
        redis=redis or RedisClient(get_settings().redis_url),
        campaign_repo=CampaignRepository(db),
        location_repo=LocationRepository(db),
        business_repo=BusinessRepository(db),
        session_repo=ReviewSessionRepository(db),
        outbox_repo=ReviewOutboxRepository(db),
        session_q_repo=SessionQuestionnaireRepository(db),
        catalog_repo=CatalogRepository(db),
        context_repo=BusinessContextRepository(db),
        review_collection_repo=ReviewCollectionRepository(db),
        generated_review_repo=GeneratedReviewRepository(db),
        generator=generator,
    )


# ----------------------------------------------------------------------
# Fake generators
# ----------------------------------------------------------------------
class RecordingGenerator:
    """Succeeds; echoes grounded input so `_validate_output` passes.
    Records the last `ReviewGenerationInput` it was handed and a call
    count."""

    def __init__(self, *, provider="fake", model="fake-1"):
        self.calls = 0
        self.last_input: ReviewGenerationInput | None = None
        self._provider = provider
        self._model = model

    async def generate(self, inputs: ReviewGenerationInput) -> ReviewGenerationResult:
        self.calls += 1
        self.last_input = inputs
        bits = [inputs.customer_words or ""]
        bits += [a.answer_text for a in inputs.qa]
        bits += list(inputs.services)
        text = " ".join(b for b in bits if b).strip() or "A good visit overall, thank you."
        return ReviewGenerationResult(
            text=text[: inputs.max_chars],
            provider=self._provider,
            model=self._model,
            prompt_tokens=11,
            completion_tokens=22,
        )


class NaturalLanguageGenerator:
    """Writes fluent prose the way a real LLM would — full sentences with
    connective words, not a verbatim echo of the input tokens — while still
    only asserting facts actually present in the input (rating, services,
    qa, customer words, business name/niche/location). Unlike
    `RecordingGenerator` (which echoes input so verbatim it trivially passes
    any overlap check regardless of corpus completeness), this exercises
    the real anti-hallucination gate the way production traffic does."""

    def __init__(self, *, provider="fake", model="fake-1"):
        self.calls = 0
        self.last_input: ReviewGenerationInput | None = None
        self._provider = provider
        self._model = model

    async def generate(self, inputs: ReviewGenerationInput) -> ReviewGenerationResult:
        self.calls += 1
        self.last_input = inputs
        highlights = ", ".join(a.answer_text for a in inputs.qa) or "the overall experience"
        service = inputs.services[0] if inputs.services else "the service"
        own_words = f" {inputs.customer_words.strip()}." if inputs.customer_words else ""
        location = f" in {inputs.location_name}" if inputs.location_name else ""
        text = (
            f"I had a wonderful visit to {inputs.business_name}{location} for {service}. "
            f"{highlights}, and I would happily come back again.{own_words}"
        )
        return ReviewGenerationResult(
            text=text[: inputs.max_chars],
            provider=self._provider,
            model=self._model,
            prompt_tokens=11,
            completion_tokens=22,
        )


class RaisingGenerator:
    def __init__(self, exc: Exception):
        self._exc = exc
        self.calls = 0

    async def generate(self, inputs):  # noqa: ARG002
        self.calls += 1
        raise self._exc


class TimeoutGenerator:
    """Simulates a generation that times out. AI-1: the `ProviderRouter`
    surfaces a real per-provider / whole-chain deadline as `asyncio.TimeoutError`
    (or a normalised `ProviderError(TIMEOUT)`); the service maps either to a
    `TIMEOUT` FAILED row. Raising directly keeps these tests independent of
    any wait_for margin."""

    def __init__(self, delay: float = 5.0):
        self._delay = delay
        self.calls = 0

    async def generate(self, inputs):  # noqa: ARG002
        self.calls += 1
        raise asyncio.TimeoutError


class MalformedGenerator:
    """Returns an object that is not a usable `ReviewGenerationResult`."""

    def __init__(self):
        self.calls = 0

    async def generate(self, inputs):  # noqa: ARG002
        self.calls += 1
        return object()


class EmptyTextGenerator:
    def __init__(self):
        self.calls = 0

    async def generate(self, inputs):  # noqa: ARG002
        self.calls += 1
        return ReviewGenerationResult(text="   ", provider="fake", model="fake-1")


class UngroundedGenerator:
    """Fluent text sharing almost no tokens with the input."""

    def __init__(self):
        self.calls = 0

    async def generate(self, inputs):  # noqa: ARG002
        self.calls += 1
        return ReviewGenerationResult(
            text=(
                "Absolutely phenomenal establishment whose peerless artisans delivered "
                "transcendent luxury beyond every conceivable expectation imaginable."
            ),
            provider="fake",
            model="fake-1",
        )
