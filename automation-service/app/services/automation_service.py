"""Orchestrates CRUD for automations and the comment-matching pipeline.

Composes (but doesn't reimplement) `AutomationMatcher`, `TemplateRenderer`,
`CooldownManager`, `TriggerCounter`, and `ActionExecutor` — each stays
narrowly responsible for one concern; this class owns the sequencing.
"""

import re
import time
import uuid

from sqlalchemy.orm.exc import StaleDataError

from app.core.account_restriction import restriction_gate
from app.core.free_tier import FREE_TIER_LIMITS
from app.models.automation import Automation
from app.models.enums import MatchType, MediaScope, TriggerType
from app.repositories.automation_repository import AutomationRepository
from app.services.action_executor import ActionExecutor, SendDMAction
from app.services.cooldown_manager import CooldownManager
from app.services.exceptions import (
    AutomationDisabled,
    AutomationNotFound,
    CooldownActive,
    InvalidRegex,
    TriggerLimitExceeded,
)
from app.services.matcher import AutomationMatcher
from app.services.trigger_counter import TriggerCounter
from sendlo_shared.account_restrictions import RestrictionState
from sendlo_shared.entitlement import get_effective_limits
from sendlo_shared.event_bus import AutomationMatchedEvent, CommentReceivedEvent
from sendlo_shared.exceptions import ConflictException, UsageLimitExceededException, ValidationException
from sendlo_shared.logging import get_logger
from sendlo_shared.redis import RedisClient
from sendlo_shared.templates import TemplateRenderer
from sendlo_shared.usage import check_and_consume, enforce_resource_limit, release, resolve_usage_period
from sendlo_shared.validators import normalize_keyword, sanitize_text

logger = get_logger("automation-service.automation_service")

MAX_KEYWORD_LENGTH = 100

# ANY_COMMENT never uses `keyword` for matching (see matcher.py::_matches) -
# this is purely a display label, needed only because `keyword`/
# `normalized_keyword` are NOT NULL columns backing two uniqueness indexes.
# A creator can override it with a custom label; this is just the default
# when they don't supply one.
ANY_COMMENT_DEFAULT_LABEL = "Any comment"


def _validate_and_normalize_keyword(keyword: str | None, *, match_type: MatchType) -> tuple[str, str]:
    """Returns `(keyword, normalized_keyword)`. Raises `ValidationException`/`InvalidRegex`.

    The raw `keyword` is preserved as-entered (lowercasing a REGEX pattern
    would silently change its meaning, e.g. `[A-Z]` -> `[a-z]`);
    `normalized_keyword` is always the casefolded form, used for
    EXACT/CONTAINS/STARTS_WITH/ENDS_WITH matching and for the DB uniqueness
    constraint (including for REGEX rows, where it just distinguishes
    distinct pattern strings — it's never used to *match* a REGEX rule).

    `ANY_COMMENT` is the one match type where an empty/omitted `keyword` is
    not an error - it defaults to `ANY_COMMENT_DEFAULT_LABEL` instead of
    raising. Every other match type keeps requiring a real, non-empty
    keyword exactly as before.
    """
    trimmed = sanitize_text(keyword) if keyword else ""
    if not trimmed:
        if match_type == MatchType.ANY_COMMENT:
            trimmed = ANY_COMMENT_DEFAULT_LABEL
        else:
            raise ValidationException(
                "Keyword must not be empty", errors=[{"field": "keyword", "message": "required"}]
            )
    if len(trimmed) > MAX_KEYWORD_LENGTH:
        raise ValidationException(
            f"Keyword must be at most {MAX_KEYWORD_LENGTH} characters",
            errors=[{"field": "keyword", "message": "too_long"}],
        )

    if match_type == MatchType.REGEX:
        try:
            re.compile(trimmed)
        except re.error as exc:
            raise InvalidRegex(
                f"Invalid regular expression: {exc}", errors=[{"field": "keyword", "message": str(exc)}]
            ) from exc
        return trimmed, trimmed.lower()

    return trimmed, normalize_keyword(trimmed)


class AutomationService:
    def __init__(
        self,
        *,
        automation_repo: AutomationRepository,
        matcher: AutomationMatcher,
        template_renderer: TemplateRenderer,
        cooldown_manager: CooldownManager,
        trigger_counter: TriggerCounter,
        action_executor: ActionExecutor,
        redis_client: RedisClient,
    ) -> None:
        self._automations = automation_repo
        self._matcher = matcher
        self._templates = template_renderer
        self._cooldowns = cooldown_manager
        self._triggers = trigger_counter
        self._actions = action_executor
        self._redis = redis_client

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------
    async def create_automation(
        self,
        *,
        user_id: uuid.UUID,
        instagram_account_id: uuid.UUID,
        keyword: str | None,
        match_type: MatchType,
        message_template: str,
        link: str | None = None,
        instagram_media_id: str | None = None,
        priority: int = 0,
        cooldown_seconds: int = 0,
        max_triggers_per_user: int | None = None,
        dry_run: bool = False,
    ) -> Automation:
        """`media_scope` is never a caller-supplied parameter — it's derived
        entirely from whether `instagram_media_id` was given, so the frontend
        (which already has the media's `platform_media_id` in hand from
        instagram-service's media list) never needs to know the enum exists.
        """
        keyword, normalized_keyword = _validate_and_normalize_keyword(keyword, match_type=match_type)
        media_scope = MediaScope.SPECIFIC_MEDIA if instagram_media_id else MediaScope.ALL_MEDIA

        # Usage & Limits Tracking, Phase 5: resource-count limit - no time
        # dimension, no Redis gate, just a live count against the
        # effective limit resolved from the entitlement cache.
        limits = await get_effective_limits(self._redis, str(user_id), free_tier_default=FREE_TIER_LIMITS)
        current_count = await self._automations.count_for_user(user_id)
        enforce_resource_limit(metric="automations", current_count=current_count, limit=limits.get("automations", 0))

        return await self._automations.create(
            user_id=user_id,
            instagram_account_id=instagram_account_id,
            keyword=keyword,
            normalized_keyword=normalized_keyword,
            message_template=message_template,
            link=link,
            match_type=match_type,
            trigger_type=TriggerType.COMMENT,
            instagram_media_id=instagram_media_id,
            media_scope=media_scope,
            priority=priority,
            cooldown_seconds=cooldown_seconds,
            max_triggers_per_user=max_triggers_per_user,
            dry_run=dry_run,
        )

    async def get_automation(self, *, user_id: uuid.UUID, automation_id: uuid.UUID) -> Automation:
        automation = await self._automations.get_by_id(automation_id)
        if automation is None or automation.user_id != user_id:
            raise AutomationNotFound()
        return automation

    async def list_automations(
        self, *, user_id: uuid.UUID, instagram_media_id: str | None = None
    ) -> list[Automation]:
        return await self._automations.list_for_user(user_id, instagram_media_id=instagram_media_id)

    async def get_media_status(
        self, *, user_id: uuid.UUID, instagram_media_ids: list[str]
    ) -> dict[str, Automation]:
        """Backs `GET /automation/media-status`: which of the given media IDs
        already have a SPECIFIC_MEDIA automation. One bulk query for a whole
        gallery page — see `AutomationRepository.list_for_user_by_media_ids`.
        """
        automations = await self._automations.list_for_user_by_media_ids(
            user_id, instagram_media_ids=instagram_media_ids
        )
        return {a.instagram_media_id: a for a in automations}

    async def update_automation(
        self,
        *,
        user_id: uuid.UUID,
        automation_id: uuid.UUID,
        keyword: str | None = None,
        match_type: MatchType | None = None,
        message_template: str | None = None,
        link: str | None = ...,
        instagram_media_id: str | None = ...,
        priority: int | None = None,
        cooldown_seconds: int | None = None,
        max_triggers_per_user: int | None = ...,
        dry_run: bool | None = None,
        enabled: bool | None = None,
    ) -> Automation:
        """`link`/`instagram_media_id`/`max_triggers_per_user` use `...`
        (Ellipsis) as "not provided", since `None` is itself a meaningful
        value for all three (clear the link / switch to ALL_MEDIA / unlimited
        triggers) — a caller that wants to clear one must pass `None`
        explicitly; omitting the argument leaves it untouched.
        """
        automation = await self.get_automation(user_id=user_id, automation_id=automation_id)

        effective_match_type = match_type if match_type is not None else automation.match_type
        if keyword is not None or match_type is not None:
            new_keyword = keyword if keyword is not None else automation.keyword
            automation.keyword, automation.normalized_keyword = _validate_and_normalize_keyword(
                new_keyword, match_type=effective_match_type
            )
        if match_type is not None:
            automation.match_type = match_type
        if message_template is not None:
            automation.message_template = message_template
        if link is not ...:
            automation.link = link
        if instagram_media_id is not ...:
            automation.instagram_media_id = instagram_media_id
            automation.media_scope = MediaScope.SPECIFIC_MEDIA if instagram_media_id else MediaScope.ALL_MEDIA
        if priority is not None:
            automation.priority = priority
        if cooldown_seconds is not None:
            automation.cooldown_seconds = cooldown_seconds
        if max_triggers_per_user is not ...:
            automation.max_triggers_per_user = max_triggers_per_user
        if dry_run is not None:
            automation.dry_run = dry_run
        if enabled is not None:
            automation.enabled = enabled

        try:
            await self._automations.save(automation)
        except StaleDataError as exc:
            raise ConflictException(
                "This automation was modified concurrently; reload and try again"
            ) from exc
        return automation

    async def delete_automation(self, *, user_id: uuid.UUID, automation_id: uuid.UUID) -> None:
        automation = await self.get_automation(user_id=user_id, automation_id=automation_id)
        await self._automations.soft_delete(automation)

    # ------------------------------------------------------------------
    # Comment -> automation matching (consumed by the comment_consumer worker)
    # ------------------------------------------------------------------
    async def process_comment_event(self, event: CommentReceivedEvent) -> AutomationMatchedEvent | None:
        """Returns the `AutomationMatchedEvent` that was published (or would have
        been, for a dry run) — `None` if nothing matched.

        Raises `CooldownActive`/`TriggerLimitExceeded`/`AutomationDisabled`/
        `UsageLimitExceededException` for the "matched but suppressed"
        cases — the comment consumer catches these and logs them as normal
        outcomes, not processing failures.
        """
        start = time.perf_counter()
        instagram_account_id = uuid.UUID(event.instagram_account_id)

        automation = await self._matcher.find_match(
            instagram_account_id=instagram_account_id,
            comment_text=event.comment_text,
            media_id=event.media_id,
        )
        if automation is None:
            logger.info(
                "automation.no_match",
                extra={"event_id": event.event_id, "instagram_account_id": event.instagram_account_id},
            )
            return None

        if not automation.enabled:
            raise AutomationDisabled()

        # Sendlo V1.1 §5.7: no match (no cooldown, quota or trigger count)
        # for an owner with an open account-deletion request — treated
        # exactly like a disabled automation. UNKNOWN is deliberately NOT
        # refused here: this step only publishes an event, and the actual
        # side effect (the Meta call) is gated fail-closed in instagram-
        # service's `MetaCallGuard`, which defers it.
        if await restriction_gate.state(automation.user_id) is RestrictionState.RESTRICTED:
            logger.info("automation.match_suppressed_account_restricted", extra={"event_id": event.event_id})
            raise AutomationDisabled()

        if await self._cooldowns.is_on_cooldown(
            automation_id=automation.id, instagram_user_id=event.commenter_instagram_id
        ):
            raise CooldownActive()

        if await self._triggers.is_exceeded(
            automation_id=automation.id,
            instagram_user_id=event.commenter_instagram_id,
            max_triggers_per_user=automation.max_triggers_per_user,
        ):
            raise TriggerLimitExceeded()

        rendered_message = self._templates.render(
            automation.message_template,
            {
                "username": event.commenter_username,
                "comment": event.comment_text,
                "keyword": automation.keyword,
                "link": automation.link,
            },
        )

        action = SendDMAction(
            automation_id=str(automation.id),
            user_id=str(automation.user_id),
            instagram_account_id=str(automation.instagram_account_id),
            recipient_id=event.commenter_instagram_id,
            comment_id=event.comment_id,
            comment_created_at=event.occurred_at,
            matched_keyword=automation.keyword,
            message=rendered_message,
            link=automation.link,
            dry_run=automation.dry_run,
            correlation_id=event.correlation_id or event.event_id,
            # Additive workflow reference (Workflow Engine Phase A) — None
            # for every automation that hasn't been migrated yet, in which
            # case instagram-service's automation_matched_consumer takes the
            # untouched legacy MessageDelivery path exactly as before.
            workflow_id=str(automation.workflow_id) if automation.workflow_id else None,
            workflow_version=automation.workflow_version,
            commenter_username=event.commenter_username,
            comment_text=event.comment_text,
        )

        # Usage & Limits Tracking, Phase 7: the automation_runs flow limit -
        # "one AutomationMatchedEvent published, non-dry-run, counted at
        # accept/dispatch time regardless of eventual downstream
        # success/failure" (locked business definition). Reserved BEFORE
        # execute() for the same reason SendDMExecutor/PublicReplyExecutor
        # reserve before their Meta call: checking only after publishing
        # would let concurrent matches race past the limit (see the gate
        # module's own docstring). A dry run never counts against or is
        # blocked by this limit - it's a preview, not a real automation run.
        period_id: str | None = None
        if not automation.dry_run:
            limits, period_id, period_end = await resolve_usage_period(
                self._redis, str(automation.user_id), free_tier_default_limits=FREE_TIER_LIMITS
            )
            gate_result = await check_and_consume(
                self._redis,
                user_id=str(automation.user_id),
                metric_key="automation_runs",
                limits=limits,
                period_id=period_id,
                period_end=period_end,
            )
            if not gate_result.allowed:
                limit = limits.get("automation_runs", 0)
                raise UsageLimitExceededException(
                    "Plan limit reached for automation_runs", metric="automation_runs", limit=limit, current=limit
                )

        try:
            result_event = await self._actions.execute(action)
        except Exception:
            # A publish failure means no AutomationMatchedEvent actually
            # went out - the reservation above must not cost quota for a
            # run that never happened (a legitimate consumer retry of this
            # same comment must see the same quota it saw the first time).
            if not automation.dry_run and period_id is not None:
                await release(
                    self._redis, user_id=str(automation.user_id), metric_key="automation_runs", period_id=period_id
                )
            raise

        # Only claimed *after* a successful execute: if cooldown/counter were
        # claimed first and `execute()` then failed (e.g. RabbitMQ publish
        # error), a legitimate consumer retry of the same comment would see
        # "already on cooldown" and silently skip it — even though nothing
        # was ever actually scheduled.
        await self._cooldowns.start_cooldown(
            automation_id=automation.id,
            instagram_user_id=event.commenter_instagram_id,
            cooldown_seconds=automation.cooldown_seconds,
        )
        await self._triggers.increment(
            automation_id=automation.id, instagram_user_id=event.commenter_instagram_id
        )

        execution_time_ms = round((time.perf_counter() - start) * 1000, 2)
        logger.info(
            "automation.matched",
            extra={
                "automation_id": str(automation.id),
                "event_id": event.event_id,
                "correlation_id": action.correlation_id,
                "match_type": automation.match_type.value,
                "execution_time_ms": execution_time_ms,
                "dry_run": automation.dry_run,
            },
        )
        return result_event
