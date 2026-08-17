"""Persistence for `Automation`. No keyword-matching logic, no calls to
instagram-service, no Redis (cooldown/trigger counters) — those are
service-layer concerns. This layer only persists whatever it's given.

Callers are responsible for computing `normalized_keyword` (see
`sendlo_shared.validators.normalize_keyword`) before calling `create`/
`save` — this layer just persists whatever it's given.

Optimistic locking: `session.flush()`/`commit()` on a stale `Automation`
(one whose `version` no longer matches the row in the database) raises
`sqlalchemy.orm.exc.StaleDataError`. Callers (the service layer) should
catch that and translate it to `sendlo_shared.exceptions.ConflictException`.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.automation import Automation
from app.models.enums import MatchType, MediaScope, TriggerType


class AutomationRepository:
    """CRUD access to the `automation.automations` table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        *,
        user_id: uuid.UUID,
        instagram_account_id: uuid.UUID,
        keyword: str,
        normalized_keyword: str,
        message_template: str,
        link: str | None = None,
        match_type: MatchType = MatchType.CONTAINS,
        trigger_type: TriggerType = TriggerType.COMMENT,
        instagram_media_id: str | None = None,
        media_scope: MediaScope = MediaScope.ALL_MEDIA,
        priority: int = 0,
        cooldown_seconds: int = 0,
        max_triggers_per_user: int | None = None,
        dry_run: bool = False,
    ) -> Automation:
        automation = Automation(
            user_id=user_id,
            instagram_account_id=instagram_account_id,
            keyword=keyword,
            normalized_keyword=normalized_keyword,
            message_template=message_template,
            link=link,
            match_type=match_type,
            trigger_type=trigger_type,
            instagram_media_id=instagram_media_id,
            media_scope=media_scope,
            priority=priority,
            cooldown_seconds=cooldown_seconds,
            max_triggers_per_user=max_triggers_per_user,
            dry_run=dry_run,
        )
        self._session.add(automation)
        await self._session.flush()
        return automation

    async def get_by_id(
        self, automation_id: uuid.UUID, *, include_deleted: bool = False
    ) -> Automation | None:
        stmt = select(Automation).where(Automation.id == automation_id)
        if not include_deleted:
            stmt = stmt.where(Automation.deleted_at.is_(None))
        return await self._session.scalar(stmt)

    async def list_for_user(
        self, user_id: uuid.UUID, *, instagram_media_id: str | None = None
    ) -> list[Automation]:
        stmt = select(Automation).where(Automation.user_id == user_id, Automation.deleted_at.is_(None))
        if instagram_media_id is not None:
            stmt = stmt.where(Automation.instagram_media_id == instagram_media_id)
        stmt = stmt.order_by(Automation.priority.desc(), Automation.created_at)
        return list(await self._session.scalars(stmt))

    async def list_enabled_for_account(
        self, instagram_account_id: uuid.UUID, *, media_id: str
    ) -> list[Automation]:
        """Used by `AutomationMatcher`: this account's active rules that apply
        to this comment's media (ALL_MEDIA rows, plus any SPECIFIC_MEDIA row
        scoped to exactly this `media_id`), priority-ordered.

        `priority` alone is not a total order — most accounts leave every
        automation at the default 0 (see `Automation.priority`'s docstring:
        it's an opt-in tie-breaker, not something every creator sets), and
        plain `ORDER BY priority DESC` leaves ties in Postgres's unspecified
        row order, which in practice tracks physical/insertion order and can
        silently change across a VACUUM or replan. `AutomationMatcher.
        find_match` takes the first match in this list, so a tied ordering
        that isn't deterministic means the "same" comment can resolve to a
        different automation than last time with no data change at all.
        `created_at DESC, id DESC` breaks ties deterministically (most
        recently created automation wins) without touching how `priority`
        itself is compared — the one documented, tested precedence
        mechanism (see `docs/frontend-integration/03-data-models-and-types.md`
        and `test_any_comment_respects_priority_ordering_any_comment_wins`:
        `ANY_COMMENT` is allowed to beat a more specific keyword rule when
        given a higher priority, on purpose). `id DESC` is the final,
        always-unique fallback for the vanishingly unlikely case of two
        rows sharing a `created_at` timestamp too.
        """
        stmt = (
            select(Automation)
            .where(
                Automation.instagram_account_id == instagram_account_id,
                Automation.enabled.is_(True),
                Automation.deleted_at.is_(None),
                (Automation.media_scope == MediaScope.ALL_MEDIA)
                | (
                    (Automation.media_scope == MediaScope.SPECIFIC_MEDIA)
                    & (Automation.instagram_media_id == media_id)
                ),
            )
            .order_by(Automation.priority.desc(), Automation.created_at.desc(), Automation.id.desc())
        )
        return list(await self._session.scalars(stmt))

    async def list_for_user_by_media_ids(
        self, user_id: uuid.UUID, *, instagram_media_ids: list[str]
    ) -> list[Automation]:
        """Bulk lookup backing `GET /automation/media-status` — one query for
        a whole gallery page instead of one round trip per media card.
        """
        if not instagram_media_ids:
            return []
        stmt = select(Automation).where(
            Automation.user_id == user_id,
            Automation.deleted_at.is_(None),
            Automation.media_scope == MediaScope.SPECIFIC_MEDIA,
            Automation.instagram_media_id.in_(instagram_media_ids),
        )
        return list(await self._session.scalars(stmt))

    async def count_for_user(self, user_id: uuid.UUID) -> int:
        """Usage & Limits Tracking, Phase 5: the `automations` resource-count
        limit - every non-deleted Automation row, regardless of `enabled`
        (a disabled automation still counts against "how many you've
        created")."""
        stmt = select(func.count()).select_from(Automation).where(
            Automation.user_id == user_id, Automation.deleted_at.is_(None)
        )
        return int(await self._session.scalar(stmt) or 0)

    async def save(self, automation: Automation) -> None:
        """Persist in-place mutations (e.g. a PATCH's partial field updates).

        Distinct from the outbox worker's pattern of one named method per
        state transition (`mark_published`, etc.) — a PATCH can touch any
        subset of a dozen optional fields, so the service layer sets
        attributes directly on the already-loaded `Automation` and calls
        this to flush, rather than this repository growing a
        combinatorial number of single-purpose update methods.

        Refreshes afterward: `updated_at` is server-generated
        (`onupdate=func.now()`), so after `flush()` the in-memory object's
        `updated_at` is stale/expired. Accessing it later (e.g. a response
        schema's `model_validate`) would otherwise trigger an implicit
        lazy-load outside of an awaited context, which async SQLAlchemy
        can't do (`MissingGreenlet`) — confirmed by an API test hitting
        exactly this on `PATCH /automation/{id}`.
        """
        await self._session.flush()
        await self._session.refresh(automation)

    async def soft_delete(self, automation: Automation) -> None:
        automation.deleted_at = datetime.now(timezone.utc)
        await self._session.flush()

    # ------------------------------------------------------------------
    # Admin-scoped (Super Admin Control Plane project) — used only by
    # `app/api/v1/internal_automation.py`. Every other method above is
    # scoped to one `user_id`; these deliberately are not.
    # ------------------------------------------------------------------
    async def list_page(
        self, *, offset: int, limit: int, enabled: bool | None = None, include_deleted: bool = False
    ) -> tuple[list[Automation], int]:
        """All-users, paginated listing for the Admin Panel's Automations
        screen — mirrors `payment-service`'s `SubscriptionRepository.list_page`
        shape exactly (same count-then-page pattern, same admin-only scope)."""
        filters = []
        if not include_deleted:
            filters.append(Automation.deleted_at.is_(None))
        if enabled is not None:
            filters.append(Automation.enabled == enabled)

        total = int(
            await self._session.scalar(select(func.count()).select_from(Automation).where(*filters)) or 0
        )
        stmt = select(Automation).where(*filters).order_by(Automation.created_at.desc()).offset(offset).limit(limit)
        items = list(await self._session.scalars(stmt))
        return items, total

    # ------------------------------------------------------------------
    # User hard-delete saga (Super Admin Control Plane project, Part
    # C1/H5) — used only by `AdminPurgeService.purge_user`. Automation
    # rows are creator-owned, non-financial content: SERVICE DELETE, not
    # RETENTION.
    # ------------------------------------------------------------------
    async def clear_workflow_links_for_user(self, user_id: uuid.UUID) -> None:
        """Breaks `Automation.workflow_id`'s reference before workflows are
        deleted — `Workflow.automation_id` also FKs back to `Automation`,
        so this two-table cycle must be broken in this direction first or
        deleting `workflows` would violate the FK constraint."""
        await self._session.execute(
            update(Automation).where(Automation.user_id == user_id).values(workflow_id=None, workflow_version=None)
        )
        await self._session.flush()

    async def delete_for_user(self, user_id: uuid.UUID) -> int:
        """Hard-delete every automation this user owns. Call
        `clear_workflow_links_for_user` and the workflow-side deletes
        first — see `AdminPurgeService.purge_user`'s ordering."""
        result = await self._session.execute(delete(Automation).where(Automation.user_id == user_id))
        await self._session.flush()
        return result.rowcount or 0

    async def count_summary(self) -> dict[str, int]:
        """Total/active/paused/soft-deleted counts for the Admin Panel's
        Automations overview tile — one query, not four round-trips."""
        stmt = select(
            func.count().label("total"),
            func.count().filter(Automation.deleted_at.is_(None), Automation.enabled.is_(True)).label("active"),
            func.count().filter(Automation.deleted_at.is_(None), Automation.enabled.is_(False)).label("paused"),
            func.count().filter(Automation.deleted_at.isnot(None)).label("deleted"),
        )
        row = (await self._session.execute(stmt)).one()
        return {"total": row.total, "active": row.active, "paused": row.paused, "deleted": row.deleted}
