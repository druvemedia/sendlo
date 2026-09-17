"""Persistence for the questionnaire catalog: niches, services,
question_sets, question_set_versions, questions, answer_options.

Read-heavy on the public path; the write side is driven only by the
admin-service-proxied bulk-upsert endpoint and the seed script.
"""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.enums import QuestionSetVersionStatus
from app.models.niche import Niche
from app.models.question import AnswerOption, Question
from app.models.question_set import QuestionSet, QuestionSetVersion
from app.models.service import Service


class CatalogRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ---- niches ----
    async def get_niche_by_id(self, niche_id: uuid.UUID) -> Niche | None:
        return await self._session.get(Niche, niche_id)

    async def get_niche_by_slug(self, slug: str) -> Niche | None:
        return await self._session.scalar(select(Niche).where(Niche.slug == slug))

    async def create_niche(self, *, slug: str, name: str) -> Niche:
        niche = Niche(slug=slug, name=name)
        self._session.add(niche)
        await self._session.flush()
        return niche

    async def list_active_niches(self) -> list[Niche]:
        return list(
            await self._session.scalars(select(Niche).where(Niche.is_active.is_(True)).order_by(Niche.name))
        )

    # GAP-5: owner catalog discovery can optionally include inactive
    # niches; ordered the same way as the active-only listing.
    async def list_all_niches(self) -> list[Niche]:
        return list(await self._session.scalars(select(Niche).order_by(Niche.name)))

    # ---- services ----
    async def get_service_by_id(self, service_id: uuid.UUID) -> Service | None:
        return await self._session.get(Service, service_id)

    async def get_service_by_slug(self, *, niche_id: uuid.UUID, slug: str) -> Service | None:
        return await self._session.scalar(
            select(Service).where(Service.niche_id == niche_id, Service.slug == slug)
        )

    async def create_service(
        self, *, niche_id: uuid.UUID, slug: str, name: str, description: str | None, position: int
    ) -> Service:
        service = Service(
            niche_id=niche_id, slug=slug, name=name, description=description, position=position
        )
        self._session.add(service)
        await self._session.flush()
        return service

    async def list_services_for_niche(
        self, niche_id: uuid.UUID, *, active_only: bool = True
    ) -> list[Service]:
        stmt = select(Service).where(Service.niche_id == niche_id)
        if active_only:
            stmt = stmt.where(Service.is_active.is_(True))
        return list(await self._session.scalars(stmt.order_by(Service.position, Service.name)))

    # ---- question sets / versions ----
    async def get_global_question_set(self, service_id: uuid.UUID) -> QuestionSet | None:
        return await self._session.scalar(
            select(QuestionSet).where(
                QuestionSet.service_id == service_id, QuestionSet.business_id.is_(None)
            )
        )

    async def get_business_question_set(
        self, *, service_id: uuid.UUID, business_id: uuid.UUID
    ) -> QuestionSet | None:
        return await self._session.scalar(
            select(QuestionSet).where(
                QuestionSet.service_id == service_id, QuestionSet.business_id == business_id
            )
        )

    # Back-compat alias — the RC-2 bulk-upsert path only ever touches the
    # global set.
    async def get_question_set_for_service(self, service_id: uuid.UUID) -> QuestionSet | None:
        return await self.get_global_question_set(service_id)

    async def get_question_set_by_id(self, question_set_id: uuid.UUID) -> QuestionSet | None:
        return await self._session.get(QuestionSet, question_set_id)

    async def create_question_set(
        self,
        *,
        service_id: uuid.UUID | None = None,
        niche_id: uuid.UUID | None = None,
        name: str,
        business_id: uuid.UUID | None = None,
    ) -> QuestionSet:
        """Exactly one of `service_id` (legacy, per-service) / `niche_id`
        (RC-8, combined) must be given — enforced at the DB level by
        `ck_review_qs_exactly_one_scope`."""
        qs = QuestionSet(
            service_id=service_id, niche_id=niche_id, name=name, business_id=business_id
        )
        self._session.add(qs)
        await self._session.flush()
        return qs

    # ---- RC-8: niche-scoped (combined) question sets ----
    async def get_niche_global_question_set(self, niche_id: uuid.UUID) -> QuestionSet | None:
        return await self._session.scalar(
            select(QuestionSet).where(
                QuestionSet.niche_id == niche_id, QuestionSet.business_id.is_(None)
            )
        )

    async def get_niche_business_question_set(
        self, *, niche_id: uuid.UUID, business_id: uuid.UUID
    ) -> QuestionSet | None:
        return await self._session.scalar(
            select(QuestionSet).where(
                QuestionSet.niche_id == niche_id, QuestionSet.business_id == business_id
            )
        )

    async def get_published_version_for_niche(
        self, niche_id: uuid.UUID, *, business_id: uuid.UUID | None = None
    ) -> QuestionSetVersion | None:
        """Resolve the live COMBINED questionnaire version for a niche: a
        business's own override first (when `business_id` is given), then
        the niche's global template. Mirrors
        `get_published_version_for_service` one level up."""
        if business_id is not None:
            biz_qs = await self.get_niche_business_question_set(
                niche_id=niche_id, business_id=business_id
            )
            if biz_qs is not None:
                biz_pub = await self.get_published_version(biz_qs.id)
                if biz_pub is not None:
                    return biz_pub
        global_qs = await self.get_niche_global_question_set(niche_id)
        if global_qs is None:
            return None
        return await self.get_published_version(global_qs.id)

    async def get_published_version(self, question_set_id: uuid.UUID) -> QuestionSetVersion | None:
        return await self._session.scalar(
            select(QuestionSetVersion).where(
                QuestionSetVersion.question_set_id == question_set_id,
                QuestionSetVersion.status == QuestionSetVersionStatus.PUBLISHED,
            )
        )

    async def get_published_version_for_service(
        self, service_id: uuid.UUID, *, business_id: uuid.UUID | None = None
    ) -> QuestionSetVersion | None:
        """Resolve the live questionnaire version for a service: a
        business's own override first (when `business_id` is given), then
        the global template."""
        if business_id is not None:
            biz_qs = await self.get_business_question_set(
                service_id=service_id, business_id=business_id
            )
            if biz_qs is not None:
                biz_pub = await self.get_published_version(biz_qs.id)
                if biz_pub is not None:
                    return biz_pub
        global_qs = await self.get_global_question_set(service_id)
        if global_qs is None:
            return None
        return await self.get_published_version(global_qs.id)

    async def get_version_by_id(self, version_id: uuid.UUID) -> QuestionSetVersion | None:
        return await self._session.get(QuestionSetVersion, version_id)

    async def list_versions_by_status(
        self, question_set_id: uuid.UUID, *, status: QuestionSetVersionStatus
    ) -> list[QuestionSetVersion]:
        return list(
            await self._session.scalars(
                select(QuestionSetVersion)
                .where(
                    QuestionSetVersion.question_set_id == question_set_id,
                    QuestionSetVersion.status == status,
                )
                .order_by(QuestionSetVersion.version.desc())
            )
        )

    async def next_version_number(self, question_set_id: uuid.UUID) -> int:
        versions = list(
            await self._session.scalars(
                select(QuestionSetVersion.version).where(
                    QuestionSetVersion.question_set_id == question_set_id
                )
            )
        )
        return max(versions, default=0) + 1

    async def archive_published_versions(self, question_set_id: uuid.UUID) -> None:
        current = await self.get_published_version(question_set_id)
        if current is not None:
            current.status = QuestionSetVersionStatus.ARCHIVED
            await self._session.flush()

    async def create_version(
        self, *, question_set_id: uuid.UUID, version: int, status: QuestionSetVersionStatus
    ) -> QuestionSetVersion:
        row = QuestionSetVersion(question_set_id=question_set_id, version=version, status=status)
        self._session.add(row)
        await self._session.flush()
        return row

    # ---- questions / options ----
    async def create_question(
        self,
        *,
        question_set_version_id: uuid.UUID,
        kind,
        prompt: str,
        position: int,
        is_required: bool,
        max_length: int | None,
    ) -> Question:
        q = Question(
            question_set_version_id=question_set_version_id,
            kind=kind,
            prompt=prompt,
            position=position,
            is_required=is_required,
            max_length=max_length,
        )
        self._session.add(q)
        await self._session.flush()
        return q

    async def create_option(
        self, *, question_id: uuid.UUID, value: str, label: str, position: int
    ) -> AnswerOption:
        opt = AnswerOption(question_id=question_id, value=value, label=label, position=position)
        self._session.add(opt)
        await self._session.flush()
        return opt

    async def get_question_by_id(self, question_id: uuid.UUID) -> Question | None:
        return await self._session.get(Question, question_id)

    async def list_questions_for_versions(
        self, version_ids: list[uuid.UUID]
    ) -> list[Question]:
        """Questions for the given pinned versions, options eager-loaded,
        ordered for stable rendering."""
        if not version_ids:
            return []
        stmt = (
            select(Question)
            .where(Question.question_set_version_id.in_(version_ids))
            .options(selectinload(Question.options))
            .order_by(Question.question_set_version_id, Question.position, Question.created_at)
        )
        return list(await self._session.scalars(stmt))

    async def list_options_for_question(self, question_id: uuid.UUID) -> list[AnswerOption]:
        return list(
            await self._session.scalars(
                select(AnswerOption)
                .where(AnswerOption.question_id == question_id)
                .order_by(AnswerOption.position, AnswerOption.created_at)
            )
        )
