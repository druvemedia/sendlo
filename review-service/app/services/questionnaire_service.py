"""RC-2/RC-8: the public service-selection + questionnaire flow.

Extends the RC-1 server-owned state machine on the GOOGLE branch only:

    RATED --select >=1 service--> SERVICE_SELECTED
    SERVICE_SELECTED --first answer--> ANSWERING
    ANSWERING --all required answered + complete--> QUESTIONNAIRE_COMPLETED

Every transition and every piece of validation happens here on the server.
No question id, service id, or option id from the public client is trusted
— each is checked against the session's own pinned questionnaire versions.
The PRIVATE branch (rating 1-3) is untouched.

RC-8 (locked product decision): selecting N services must not multiply the
questionnaire into N services' worth of questions. `select_services` now
resolves ONE combined `QuestionSetVersion` per session — scoped to the
business's niche, business-override-then-global, same resolution pattern
as the legacy per-service lookup one level down — and pins that same
version onto every `SessionSelectedService` row. All N selections are
still stored and still reach `ReviewGenerationInput.services`; only the
number of *questions asked* stops scaling with N.

Fallback: a niche with no combined `QuestionSet` configured yet (every
niche today, until Super Admin authors one) falls back to the original
RC-2 behaviour untouched — one `QuestionSetVersion` resolved per selected
service, unioned. This is not "inventing" anything: it is the existing,
already-published catalog data, so existing businesses/sessions keep
working exactly as they do today until a combined set is deliberately
configured for their niche.
"""

import uuid
from dataclasses import dataclass

from app.core.config import Settings
from app.models.enums import QuestionKind, ReviewRoute, SessionState
from app.models.review_session import ReviewSession
from app.models.service import Service
from app.repositories.business_repository import BusinessRepository
from app.repositories.business_service_repository import BusinessServiceRepository
from app.repositories.campaign_repository import CampaignRepository
from app.repositories.catalog_repository import CatalogRepository
from app.repositories.location_repository import LocationRepository
from app.repositories.review_outbox_repository import ReviewOutboxRepository
from app.repositories.review_session_repository import ReviewSessionRepository
from app.repositories.session_questionnaire_repository import SessionQuestionnaireRepository
from app.services.campaign_resolver import (
    CampaignContext,
    load_flow_session,
    resolve_active_campaign,
)
from sendlo_shared.event_bus import (
    ReviewQuestionAnsweredEvent,
    ReviewQuestionnaireCompletedEvent,
    ReviewServiceSelectedEvent,
)
from sendlo_shared.exceptions import ConflictException, NotFoundException, ValidationException
from sendlo_shared.utils import utcnow

_SELECT_STATES = {SessionState.RATED, SessionState.SERVICE_SELECTED}
_ANSWER_STATES = {SessionState.SERVICE_SELECTED, SessionState.ANSWERING}
_VIEW_STATES = {
    SessionState.SERVICE_SELECTED,
    SessionState.ANSWERING,
    SessionState.QUESTIONNAIRE_COMPLETED,
}

# RC-8 locked product decision: a combined (niche-scoped) questionnaire
# shows at most this many questions per session — regardless of how many
# questions its published QuestionSetVersion actually contains, and
# regardless of how many services were selected. This is a pure count
# policy, applied identically for every niche; the question's own wording
# stays entirely data-driven via the existing QuestionSet/Question tables.
# Legacy per-service sets (the fallback below) are uncapped, unchanged.
_MAX_COMBINED_QUESTIONS = 1


@dataclass
class AnswerInput:
    question_id: uuid.UUID
    option_ids: list[uuid.UUID] | None = None
    text: str | None = None


@dataclass
class CompletionResult:
    session: ReviewSession
    google_review_url: str | None
    already_complete: bool


class QuestionnaireService:
    def __init__(
        self,
        *,
        settings: Settings,
        campaign_repo: CampaignRepository,
        location_repo: LocationRepository,
        business_repo: BusinessRepository,
        session_repo: ReviewSessionRepository,
        outbox_repo: ReviewOutboxRepository,
        catalog_repo: CatalogRepository,
        offering_repo: BusinessServiceRepository,
        session_q_repo: SessionQuestionnaireRepository,
    ) -> None:
        self._settings = settings
        self._campaigns = campaign_repo
        self._locations = location_repo
        self._businesses = business_repo
        self._sessions = session_repo
        self._outbox = outbox_repo
        self._catalog = catalog_repo
        self._offerings = offering_repo
        self._sq = session_q_repo

    # ------------------------------------------------------------------
    # Resolution / guards
    # ------------------------------------------------------------------
    async def _resolve(self, public_token: str) -> CampaignContext:
        return await resolve_active_campaign(
            settings=self._settings,
            campaign_repo=self._campaigns,
            location_repo=self._locations,
            business_repo=self._businesses,
            public_token=public_token,
        )

    async def _load_flow_session(
        self, public_token: str, session_token: str
    ) -> tuple[CampaignContext, ReviewSession]:
        return await load_flow_session(
            settings=self._settings,
            campaign_repo=self._campaigns,
            location_repo=self._locations,
            business_repo=self._businesses,
            session_repo=self._sessions,
            public_token=public_token,
            session_token=session_token,
        )

    @staticmethod
    def _require_google_route(session: ReviewSession) -> None:
        if session.route is None:
            raise ConflictException("Submit a rating before starting the questionnaire")
        if session.route is not ReviewRoute.GOOGLE:
            raise ConflictException("This review session did not qualify for the questionnaire")

    # ------------------------------------------------------------------
    # 1. Available services (no session)
    # ------------------------------------------------------------------
    async def list_services(self, public_token: str) -> list[Service]:
        ctx = await self._resolve(public_token)
        if ctx.business.niche_id is None:
            return []
        enabled_ids = set(await self._offerings.list_enabled_service_ids(ctx.business.id))
        if not enabled_ids:
            return []
        catalog = await self._catalog.list_services_for_niche(ctx.business.niche_id, active_only=True)

        combined_version = await self._catalog.get_published_version_for_niche(
            ctx.business.niche_id, business_id=ctx.business.id
        )
        if combined_version is not None:
            # RC-8 combined mode: the questionnaire no longer depends on
            # which service was picked, so every enabled/active catalog
            # service is selectable.
            return [s for s in catalog if s.id in enabled_ids]

        # Fallback (no combined set configured for this niche yet): a
        # service is selectable only if a PUBLISHED questionnaire version
        # resolves for it (this business's override, else the global
        # template) — the original RC-2 behaviour. One without one is
        # hidden from the customer entirely.
        selectable: list[Service] = []
        for s in catalog:
            if s.id not in enabled_ids:
                continue
            if await self._catalog.get_published_version_for_service(
                s.id, business_id=ctx.business.id
            ) is not None:
                selectable.append(s)
        return selectable

    # ------------------------------------------------------------------
    # 2. Select service(s)
    # ------------------------------------------------------------------
    async def select_services(
        self, public_token: str, *, session_token: str, service_ids: list[uuid.UUID]
    ) -> dict:
        ctx, session = await self._load_flow_session(public_token, session_token)
        self._require_google_route(session)
        if session.state not in _SELECT_STATES:
            raise ConflictException("Services can no longer be changed for this session")

        wanted = list(dict.fromkeys(service_ids))
        if not wanted:
            raise ValidationException("Select at least one service")
        if len(wanted) > self._settings.max_services_per_session:
            raise ValidationException(
                f"At most {self._settings.max_services_per_session} services can be selected"
            )

        enabled_ids = set(await self._offerings.list_enabled_service_ids(ctx.business.id))

        # RC-8: resolve ONE combined questionnaire version for the whole
        # session up front — business override, else the niche's global
        # template. Every selected service pins this SAME version, so the
        # question count no longer scales with the number of selections.
        combined_version = None
        if ctx.business.niche_id is not None:
            combined_version = await self._catalog.get_published_version_for_niche(
                ctx.business.niche_id, business_id=ctx.business.id
            )

        resolved: list[tuple[Service, uuid.UUID]] = []
        for sid in wanted:
            service = await self._catalog.get_service_by_id(sid)
            if service is None or not service.is_active or sid not in enabled_ids:
                # Uniform "not available" — never leaks whether the id
                # exists under another business/niche.
                raise NotFoundException("One or more selected services are not available")
            if combined_version is not None:
                # Combined mode: catalog membership (checked above) is all
                # that's required — the questionnaire itself is shared.
                version_id = combined_version.id
            else:
                # Fallback: no combined set configured for this niche yet
                # — resolve one version per service, exactly as RC-2 did.
                # A service with no PUBLISHED version anywhere is not
                # selectable — same uniform rejection, and the pinned id
                # is therefore never NULL.
                version = await self._catalog.get_published_version_for_service(
                    sid, business_id=ctx.business.id
                )
                if version is None:
                    raise NotFoundException("One or more selected services are not available")
                version_id = version.id
            resolved.append((service, version_id))

        # Re-selection wipes any prior selection + answers (only reachable
        # from RATED / SERVICE_SELECTED, i.e. before ANSWERING, so this can
        # never discard a partially-answered questionnaire silently — that
        # path is a 409 above).
        await self._sq.clear_answers(session.id)
        await self._sq.clear_selected_services(session.id)
        for pos, (service, version_id) in enumerate(resolved):
            await self._sq.add_selected_service(
                session_id=session.id,
                service_id=service.id,
                question_set_version_id=version_id,
                position=pos,
            )

        await self._sessions.set_state(session, state=SessionState.SERVICE_SELECTED)

        await self._outbox.enqueue(
            ReviewServiceSelectedEvent(
                business_id=str(ctx.business.id),
                location_id=str(ctx.location.id),
                campaign_id=str(ctx.campaign.id),
                session_id=str(session.id),
                service_ids=[str(s.id) for s, _ in resolved],
                service_slugs=[s.slug for s, _ in resolved],
                question_set_version_ids=[str(v) for _, v in resolved],
            )
        )
        return await self._build_summary(session)

    # ------------------------------------------------------------------
    # 3. Get questionnaire
    # ------------------------------------------------------------------
    async def get_questionnaire(self, public_token: str, *, session_token: str) -> dict:
        _, session = await self._load_flow_session(public_token, session_token)
        self._require_google_route(session)
        if session.state not in _VIEW_STATES:
            raise ConflictException("Select a service before viewing the questionnaire")
        return await self._build_summary(session)

    # ------------------------------------------------------------------
    # 4. Submit answers
    # ------------------------------------------------------------------
    async def submit_answers(
        self, public_token: str, *, session_token: str, answers: list[AnswerInput]
    ) -> dict:
        ctx, session = await self._load_flow_session(public_token, session_token)
        self._require_google_route(session)
        if session.state is SessionState.QUESTIONNAIRE_COMPLETED:
            raise ConflictException("The questionnaire is already complete")
        if session.state not in _ANSWER_STATES:
            raise ConflictException("Select a service before answering the questionnaire")
        if not answers:
            raise ValidationException("No answers submitted")

        questions_by_id = await self._pinned_questions(session.id)

        for ans in answers:
            question = questions_by_id.get(ans.question_id)
            if question is None:
                raise NotFoundException("A submitted question is not part of this questionnaire")
            option_ids, text_value = _validate_answer(
                question, ans, default_text_max=self._settings.answer_text_max_length
            )
            _row, created = await self._sq.upsert_answer(
                session_id=session.id,
                question_id=question.id,
                question_set_version_id=question.question_set_version_id,
                selected_option_ids=option_ids,
                text_value=text_value,
            )
            if created:
                await self._outbox.enqueue(
                    ReviewQuestionAnsweredEvent(
                        business_id=str(ctx.business.id),
                        location_id=str(ctx.location.id),
                        campaign_id=str(ctx.campaign.id),
                        session_id=str(session.id),
                        question_id=str(question.id),
                        question_set_version_id=str(question.question_set_version_id),
                        question_kind=question.kind.value,
                    )
                )

        if session.state is SessionState.SERVICE_SELECTED:
            await self._sessions.set_state(session, state=SessionState.ANSWERING)
        return await self._build_summary(session)

    # ------------------------------------------------------------------
    # 5. Complete
    # ------------------------------------------------------------------
    async def complete(self, public_token: str, *, session_token: str) -> CompletionResult:
        ctx, session = await self._load_flow_session(public_token, session_token)
        self._require_google_route(session)

        if session.state is SessionState.QUESTIONNAIRE_COMPLETED:
            return CompletionResult(
                session=session,
                google_review_url=ctx.effective_google_review_url,
                already_complete=True,
            )
        if session.state not in _ANSWER_STATES:
            raise ConflictException("Select a service before completing the questionnaire")

        questions_by_id = await self._pinned_questions(session.id)
        answers_by_qid = {a.question_id: a for a in await self._sq.list_answers(session.id)}
        missing = [
            q
            for q in questions_by_id.values()
            if q.is_required and not _has_valid_answer(answers_by_qid.get(q.id), q)
        ]
        if missing:
            raise ConflictException(
                f"{len(missing)} required question(s) still need an answer"
            )

        await self._sessions.mark_questionnaire_complete(session, at=utcnow())

        selected = await self._sq.list_selected_services(session.id)
        await self._outbox.enqueue(
            ReviewQuestionnaireCompletedEvent(
                business_id=str(ctx.business.id),
                location_id=str(ctx.location.id),
                campaign_id=str(ctx.campaign.id),
                session_id=str(session.id),
                service_ids=[str(s.service_id) for s in selected],
                question_count=len(questions_by_id),
                answered_count=len(answers_by_qid),
            )
        )
        return CompletionResult(
            session=session,
            google_review_url=ctx.effective_google_review_url,
            already_complete=False,
        )

    # ------------------------------------------------------------------
    # Shared helpers
    # ------------------------------------------------------------------
    async def _session_questions(self, session_id: uuid.UUID) -> tuple[list, set[uuid.UUID]]:
        """The questions "in" a session's questionnaire, plus the set of
        pinned version ids that are RC-8 niche-scoped (combined) rather
        than legacy per-service ones.

        Shared by `_pinned_questions` (answer validation — an id not
        returned here is rejected as foreign) and `_build_summary`
        (rendering), so the two can never disagree about what the
        customer is actually being asked. `list_questions_for_versions`
        already orders by `(version, position, created_at)`, so capping
        the first `_MAX_COMBINED_QUESTIONS` per niche-scoped version below
        deterministically keeps the lowest-position question(s).
        """
        selected = await self._sq.list_selected_services(session_id)
        version_ids = list(
            dict.fromkeys(s.question_set_version_id for s in selected if s.question_set_version_id)
        )
        niche_scoped: set[uuid.UUID] = set()
        for vid in version_ids:
            version_row = await self._catalog.get_version_by_id(vid)
            qs_row = (
                await self._catalog.get_question_set_by_id(version_row.question_set_id)
                if version_row is not None
                else None
            )
            if qs_row is not None and qs_row.niche_id is not None:
                niche_scoped.add(vid)

        questions = await self._catalog.list_questions_for_versions(version_ids)
        if niche_scoped:
            capped = []
            count_per_version: dict[uuid.UUID, int] = {}
            for q in questions:
                if q.question_set_version_id in niche_scoped:
                    seen = count_per_version.get(q.question_set_version_id, 0)
                    if seen >= _MAX_COMBINED_QUESTIONS:
                        continue
                    count_per_version[q.question_set_version_id] = seen + 1
                capped.append(q)
            questions = capped
        return questions, niche_scoped

    async def _pinned_questions(self, session_id: uuid.UUID) -> dict[uuid.UUID, object]:
        questions, _ = await self._session_questions(session_id)
        return {q.id: q for q in questions}

    async def _build_summary(self, session: ReviewSession) -> dict:
        selected = await self._sq.list_selected_services(session.id)
        questions, niche_scoped = await self._session_questions(session.id)
        # A niche-scoped (combined) question isn't "owned" by any one of
        # the selected services, so it carries no service attribution —
        # the Collector UI already renders that group label conditionally
        # and simply omits it when service_slug is null.
        version_to_service: dict[uuid.UUID, uuid.UUID] = {
            s.question_set_version_id: s.service_id
            for s in selected
            if s.question_set_version_id is not None and s.question_set_version_id not in niche_scoped
        }
        service_rows = {}
        for s in selected:
            svc = await self._catalog.get_service_by_id(s.service_id)
            if svc is not None:
                service_rows[s.service_id] = svc

        answers = {a.question_id: a for a in await self._sq.list_answers(session.id)}

        q_out = []
        required_remaining = 0
        for q in questions:
            service_id = version_to_service.get(q.question_set_version_id)
            svc = service_rows.get(service_id)
            answer = answers.get(q.id)
            if q.is_required and not _has_valid_answer(answer, q):
                required_remaining += 1
            q_out.append(
                {
                    "id": str(q.id),
                    "service_id": str(service_id) if service_id else None,
                    "service_slug": svc.slug if svc else None,
                    "kind": q.kind.value,
                    "prompt": q.prompt,
                    "position": q.position,
                    "is_required": q.is_required,
                    "max_length": q.max_length,
                    "options": [
                        {"id": str(o.id), "value": o.value, "label": o.label, "position": o.position}
                        for o in q.options
                    ],
                    "answer": _answer_out(answer),
                }
            )

        return {
            "state": session.state.value,
            "services": [
                {
                    "id": str(s.service_id),
                    "slug": service_rows[s.service_id].slug if s.service_id in service_rows else None,
                    "name": service_rows[s.service_id].name if s.service_id in service_rows else None,
                    "question_set_version_id": str(s.question_set_version_id)
                    if s.question_set_version_id
                    else None,
                    "position": s.position,
                }
                for s in selected
            ],
            "questions": q_out,
            "question_count": len(questions),
            "answered_count": len(answers),
            "required_remaining": required_remaining,
        }


# ----------------------------------------------------------------------
# Answer validation (pure functions)
# ----------------------------------------------------------------------
def _option_ids_for(question) -> set[uuid.UUID]:
    return {o.id for o in question.options}


def _validate_answer(question, ans: AnswerInput, *, default_text_max: int):
    kind = question.kind
    text = (ans.text or "").strip() or None
    option_ids = list(dict.fromkeys(ans.option_ids or []))

    if kind is QuestionKind.TEXT:
        if option_ids:
            raise ValidationException("A text question does not take options")
        if not text:
            raise ValidationException("A text answer must not be empty")
        limit = question.max_length or default_text_max
        if len(text) > limit:
            raise ValidationException(f"Answer exceeds the {limit}-character limit")
        return None, text

    if text:
        raise ValidationException("A choice question does not take free text")
    valid = _option_ids_for(question)
    if kind is QuestionKind.SINGLE_SELECT:
        if len(option_ids) != 1:
            raise ValidationException("A single-select answer needs exactly one option")
    else:  # MULTI_SELECT
        if not option_ids:
            raise ValidationException("A multi-select answer needs at least one option")
    if any(oid not in valid for oid in option_ids):
        raise ValidationException("An option does not belong to this question")
    return option_ids, None


def _has_valid_answer(answer, question) -> bool:
    if answer is None:
        return False
    if question.kind is QuestionKind.TEXT:
        return bool(answer.text_value and answer.text_value.strip())
    return bool(answer.selected_option_ids)


def _answer_out(answer) -> dict | None:
    if answer is None:
        return None
    if answer.text_value is not None:
        return {"text": answer.text_value}
    return {"option_ids": [str(oid) for oid in (answer.selected_option_ids or [])]}
