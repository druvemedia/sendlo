"""The rules engine (plan §4/§7) — turns a matched domain event, a
scheduled-check hit, OR a campaign recipient into `PENDING` (or
`SUPPRESSED`) `notification_deliveries` rows, one per recipient x channel
(one per recipient x device for PUSH). Used by `notification-event-
consumer`'s handler (`handle_event`), `notification-scheduled-poller`'s
tick (`handle_scheduled_check`, Gate 6, and `dispatch_campaign_batch`,
Gate 7) — all three funnel into the same private `_dispatch_channel_for_
recipient`, so channel/preference/PUSH-fan-out/idempotency behavior is
identical regardless of which trigger matched it, per plan §7's "one
unified pipeline, multiple entry points" design.

Idempotency is `NotificationDeliveryRepository.create_if_not_duplicate`'s
job (a DB-level partial unique index, defense-in-depth beyond the RabbitMQ
consumer's own Redis lock — see that repository's docstring); this service
never checks for an existing row itself before inserting, by design — the
insert-and-catch-conflict idiom is simpler and race-free under concurrent
redelivery, unlike a check-then-insert.
"""

import uuid
from collections.abc import Callable

from app.core.config import Settings
from app.core.notification_links import ROUTE_MAP
from app.models.enums import Channel, DeliveryStatus, PreferenceTier, TriggerType
from app.models.notification_delivery import NotificationDelivery
from app.repositories.device_token_repository import DeviceTokenRepository
from app.repositories.notification_condition_state_repository import NotificationConditionStateRepository
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository
from app.repositories.notification_preference_repository import NotificationPreferenceRepository
from app.repositories.notification_rule_repository import NotificationRuleRepository
from app.repositories.notification_template_repository import NotificationTemplateRepository
from app.repositories.notification_template_version_repository import NotificationTemplateVersionRepository
from app.repositories.purged_subject_repository import PurgedSubjectRepository
from app.services.delivery_dispatch_service import PUSH_DISABLED_REASON
from app.services.event_notifications import (
    COLLAPSE_KEYS,
    CONDITION_FIELDS,
    CONDITION_TRANSITIONS,
    EVENT_EXTRACTORS,
    EVENT_GATES,
    NOTIFY_ON_ACTIVATION,
    matches_condition,
)
from app.services.scheduled_checks import ScheduledCheckHit
from sendlo_shared.event_bus import BaseEvent, WorkflowStepFailedEvent
from sendlo_shared.logging import get_logger
from sendlo_shared.utils import utcnow

logger = get_logger("notification-service.rules_engine_service")

# One entry per EVENT-type `trigger_source` this service knows how to turn
# into template variables. Deliberately explicit per event type (not a
# generic "dump every field" reflection) — a template's variable allowlist
# (`app/core/variable_allowlist.py`) must always be a subset of what's
# actually extracted here, and keeping extraction explicit makes that
# relationship auditable at a glance.
_VariableExtractor = Callable[[BaseEvent, Settings], dict]


def _extract_workflow_step_failed_variables(event: WorkflowStepFailedEvent, settings: Settings) -> dict:
    return {
        "automation_id": event.automation_id,
        "workflow_id": event.workflow_id,
        "error_message": event.error_message,
        "step_type": event.step_type,
        "attempts": str(event.attempts),
        # Unified Notifications Phase 0: `/automations/{id}` does not exist on the website; the route map's
        # `instagram_automations` destination is where automations are listed (app/core/notification_links.py).
        "dashboard_url": f"{settings.frontend_base_url}{ROUTE_MAP['instagram_automations'].in_app_path}",
    }


_VARIABLE_EXTRACTORS: dict[str, _VariableExtractor] = {
    "workflow_step.failed": _extract_workflow_step_failed_variables,
    # Unified Notifications Phase 1 — see `app/services/event_notifications.py`.
    **EVENT_EXTRACTORS,
}

# Per-`trigger_source` condition matchers (plan §5's `NotificationRule.
# condition` — "interpreted by that check's own handler code, not a
# generic rule-condition evaluator"). Empty for Gate 2 (the seeded rule has
# no condition); a `trigger_source` with no registered matcher fails
# closed if a rule ever sets a condition on it, rather than silently
# matching everything.
_CONDITION_MATCHERS: dict[str, Callable[[BaseEvent, dict], bool]] = {
    # Unified Notifications Phase 1: field equality / membership on an allowlisted set of fields per event.
    source: matches_condition for source in CONDITION_FIELDS
}


def _matches_condition(event: BaseEvent, trigger_source: str, condition: dict) -> bool:
    matcher = _CONDITION_MATCHERS.get(trigger_source)
    if matcher is None:
        logger.warning(
            "rules_engine_service.condition_without_matcher",
            extra={"trigger_source": trigger_source, "condition": condition},
        )
        return False
    return matcher(event, condition)


_CHANNEL_PREFERENCE_KEY = {Channel.EMAIL: "email", Channel.PUSH: "push", Channel.IN_APP: "in_app", Channel.SMS: "sms"}


class RulesEngineService:
    def __init__(
        self,
        *,
        settings: Settings,
        rule_repo: NotificationRuleRepository,
        template_repo: NotificationTemplateRepository,
        template_version_repo: NotificationTemplateVersionRepository,
        delivery_repo: NotificationDeliveryRepository,
        preference_repo: NotificationPreferenceRepository,
        device_token_repo: DeviceTokenRepository,
        purged_subject_repo: PurgedSubjectRepository | None = None,
        condition_state_repo: NotificationConditionStateRepository | None = None,
    ) -> None:
        self._settings = settings
        # Unified Notifications Phase 1: same session (and so the same transaction) as the deliveries.
        self._conditions = condition_state_repo or NotificationConditionStateRepository(delivery_repo.session)
        self._rules = rule_repo
        # H1 / M-1: defaults to the delivery repository's session, so the guard can never be left out and always runs
        # in the same transaction as the delivery it protects.
        self._purged_subjects = purged_subject_repo or PurgedSubjectRepository(delivery_repo.session)
        self._templates = template_repo
        self._versions = template_version_repo
        self._deliveries = delivery_repo
        self._preferences = preference_repo
        self._device_tokens = device_token_repo

    async def handle_event(self, event: BaseEvent) -> None:
        extractor = _VARIABLE_EXTRACTORS.get(event.event_name)
        raw_user_id = getattr(event, "user_id", None)
        if extractor is None or raw_user_id is None:
            # No rule for this event type can ever produce a renderable
            # delivery without both a known variable extractor and a
            # recipient — nothing to do. Not an error: most events on the
            # consumer's routing-key allowlist have no rule yet (plan §7).
            return
        try:
            recipient_user_id = uuid.UUID(raw_user_id)
        except (ValueError, AttributeError):
            logger.warning(
                "rules_engine_service.malformed_user_id",
                extra={"event_name": event.event_name, "event_id": event.event_id, "user_id": raw_user_id},
            )
            return

        # Unified Notifications Phase 1: events that must never notify anyone (first-sync backfill, a replay,
        # an abandoned checkout, a failed sign-in, ...) stop here, before any state is touched.
        gate = EVENT_GATES.get(event.event_name)
        if gate is not None and not gate(event, utcnow()):
            logger.info(
                "rules_engine_service.event_not_notifiable",
                extra={"event_name": event.event_name, "event_id": event.event_id},
            )
            return

        # Condition state is recorded even when no rule is enabled, so enabling one later does not
        # announce a condition that was already open.
        activated = await self._apply_condition(event, recipient_user_id)

        rules = await self._rules.list_enabled_for_trigger(
            trigger_type=TriggerType.EVENT, trigger_source=event.event_name
        )
        if not rules:
            return

        variables = extractor(event, self._settings)

        for rule in rules:
            if rule.condition and not _matches_condition(event, rule.trigger_source, rule.condition):
                continue
            required_condition = NOTIFY_ON_ACTIVATION.get(rule.notification_key)
            if required_condition is not None and required_condition not in activated:
                logger.info(
                    "rules_engine_service.condition_already_open",
                    extra={"notification_key": rule.notification_key, "event_id": event.event_id},
                )
                continue
            # Burst control / idempotency beyond the event id (see `event_notifications.COLLAPSE_KEYS`).
            collapse = COLLAPSE_KEYS.get(rule.notification_key)
            triggering_event_id = collapse(event) if collapse is not None else event.event_id

            for channel_value in rule.channels:
                await self._dispatch_channel_for_recipient(
                    rule_notification_key=rule.notification_key,
                    channel=Channel(channel_value),
                    recipient_user_id=recipient_user_id,
                    triggering_event_id=triggering_event_id,
                    correlation_id=event.correlation_id,
                    variables=variables,
                )

    async def _apply_condition(self, event: BaseEvent, recipient_user_id: uuid.UUID) -> set[str]:
        """Unified Notifications Phase 1: the condition this event opens or closes, if any. Returns the
        condition keys this event turned from resolved to unresolved (at most one)."""
        transition = CONDITION_TRANSITIONS.get(event.event_name)
        update = transition(event) if transition is not None else None
        if update is None:
            return set()
        if await self._purged_subjects.is_purged(recipient_user_id):
            return set()  # nothing is ever written for a deleted account
        opened = await self._conditions.apply(
            user_id=recipient_user_id, condition_key=update.condition_key, subject_key=update.subject_key,
            active=update.active, occurred_at=event.occurred_at,
        )
        return {update.condition_key} if opened else set()

    async def handle_scheduled_check(self, *, check_name: str, hits: list[ScheduledCheckHit]) -> int:
        """Gate 6 — the `SCHEDULED_CHECK` counterpart to `handle_event`.
        `hits` (already resolved by `ScheduledCheckService`'s own peer-
        service call) stand in for "the event," one per eligible
        (user, condition-instance) pair; `hit.dedup_key` takes `event.
        event_id`'s place as the idempotency-index key. Returns the number
        of hits processed (not deliveries created — a hit can fan out to
        zero, one, or several rows depending on channels/devices/dupes),
        for the poller's own tick log."""
        rules = await self._rules.list_enabled_for_trigger(
            trigger_type=TriggerType.SCHEDULED_CHECK, trigger_source=check_name
        )
        if not rules:
            return 0

        for hit in hits:
            for rule in rules:
                for channel_value in rule.channels:
                    await self._dispatch_channel_for_recipient(
                        rule_notification_key=rule.notification_key,
                        channel=Channel(channel_value),
                        recipient_user_id=hit.user_id,
                        triggering_event_id=hit.dedup_key,
                        correlation_id=None,
                        variables=hit.variables,
                    )
        return len(hits)

    async def dispatch_campaign_batch(
        self, *, campaign_id: uuid.UUID, notification_key: str, channels: list[str], recipient_user_ids: list[uuid.UUID]
    ) -> None:
        """Gate 7 — a manual campaign's fan-out for one batch of
        recipients. Deliberately skips `NotificationRule` entirely: a
        campaign carries its own `notification_key`/`channels` directly
        (no rule row, no `trigger_type` match), but every other step —
        template/version lookup, MANDATORY/OPTIONAL/MARKETING preference
        suppression (`marketing_opt_in` exclusion included, for free, via
        the SAME `_is_suppressed` an event/scheduled-check delivery
        already uses), PUSH per-device fan-out, and idempotent creation
        against `notification_deliveries`' `campaign_id`-keyed dedup index
        — is identical to `handle_event`/`handle_scheduled_check`, via the
        same shared `_dispatch_channel_for_recipient`. `ad_hoc_content`
        campaigns never reach this method directly with raw content: they
        are converted into a real, synthetic, published template+version
        at campaign-creation time (see `NotificationCampaignService`), so
        `notification_key` here always resolves through the normal
        template lookup — no second content path.
        """
        for channel_value in channels:
            channel = Channel(channel_value)
            for recipient_user_id in recipient_user_ids:
                await self._dispatch_channel_for_recipient(
                    rule_notification_key=notification_key,
                    channel=channel,
                    recipient_user_id=recipient_user_id,
                    campaign_id=campaign_id,
                    correlation_id=None,
                    variables={},
                )

    async def _dispatch_channel_for_recipient(
        self,
        *,
        rule_notification_key: str,
        channel: Channel,
        recipient_user_id: uuid.UUID,
        triggering_event_id: str | None = None,
        campaign_id: uuid.UUID | None = None,
        correlation_id: str | None,
        variables: dict,
    ) -> None:
        """The one place a `notification_deliveries` row is actually
        created, shared by `handle_event`, `handle_scheduled_check`, and
        (Gate 7) `dispatch_campaign_batch` — channel/preference/PUSH-fan-
        out/idempotency behavior can never drift between an event-
        triggered, a scheduled-check-triggered, or a campaign-triggered
        notification, because all three call this. Exactly one of
        `triggering_event_id`/`campaign_id` is set per call — which one
        determines which of `notification_deliveries`' two partial unique
        dedup indexes actually applies to the row (see that model's own
        docstring); passing neither is a caller bug, not something this
        method defends against, since every real caller always sets one."""
        # H1 / M-1: never create a delivery for a user whose notifications were purged by the account deletion — the
        # deletion's own later steps (e.g. `subscription.cancelled`), late, retried and DLQ-replayed events all reach
        # here. Shared advisory lock + check in this transaction, before anything is written.
        if await self._purged_subjects.is_purged(recipient_user_id):
            logger.info(
                "rules_engine_service.dropped_purged_subject",
                extra={"notification_key": rule_notification_key, "channel": channel.value,
                       "triggering_event_id": triggering_event_id},
            )
            return
        template = await self._templates.get_by_key_channel(notification_key=rule_notification_key, channel=channel)
        if template is None:
            logger.warning(
                "rules_engine_service.no_template",
                extra={"notification_key": rule_notification_key, "channel": channel.value},
            )
            return
        version = await self._versions.get_published_for_template(template.id)
        if version is None:
            logger.warning(
                "rules_engine_service.no_published_version",
                extra={"notification_key": rule_notification_key, "channel": channel.value},
            )
            return

        suppressed = await self._is_suppressed(
            user_id=recipient_user_id, preference_tier=template.preference_tier, channel=channel
        )

        if channel == Channel.PUSH:
            # Plan §12: PUSH fans out to ONE ROW PER VALID DEVICE, unlike
            # every other channel's one-row-per-recipient shape — a stale
            # token on one of a user's N devices is tracked and retried
            # independently of the others.
            device_tokens = await self._device_tokens.list_valid_for_user(recipient_user_id)
            if not device_tokens:
                logger.info(
                    "rules_engine_service.no_valid_device_tokens",
                    extra={"notification_key": rule_notification_key, "user_id": str(recipient_user_id)},
                )
                return
            # Unified Notifications Phase 2 (E1): push switched off (`NOTIFICATIONS_PUSH_ENABLED`) -> every PUSH row
            # is written SUPPRESSED with the reason, whatever the tier (MANDATORY too), so nothing is queued. The
            # rows are still written: redelivery stays deduplicated, and switching push on later sends no backlog.
            push_disabled = not self._settings.notifications_push_enabled
            for device_token in device_tokens:
                delivery = NotificationDelivery(
                    notification_key=rule_notification_key,
                    channel=channel,
                    recipient_user_id=recipient_user_id,
                    template_version_id=version.id,
                    triggering_event_id=triggering_event_id,
                    campaign_id=campaign_id,
                    correlation_id=correlation_id,
                    variables=variables,
                    device_token_id=device_token.id,
                    status=DeliveryStatus.SUPPRESSED if suppressed or push_disabled else DeliveryStatus.PENDING,
                    last_error=PUSH_DISABLED_REASON if push_disabled else None,
                )
                created = await self._deliveries.create_if_not_duplicate(delivery)
                logger.info(
                    "rules_engine_service.delivery_created" if created is not None else "rules_engine_service.duplicate_skipped",
                    extra={
                        "notification_key": rule_notification_key, "channel": channel.value,
                        "triggering_event_id": triggering_event_id, "campaign_id": str(campaign_id) if campaign_id else None,
                        "suppressed": suppressed, "push_disabled": push_disabled, "device_token_id": str(device_token.id),
                    },
                )
            return

        delivery = NotificationDelivery(
            notification_key=rule_notification_key,
            channel=channel,
            recipient_user_id=recipient_user_id,
            template_version_id=version.id,
            triggering_event_id=triggering_event_id,
            campaign_id=campaign_id,
            correlation_id=correlation_id,
            variables=variables,
            status=DeliveryStatus.SUPPRESSED if suppressed else DeliveryStatus.PENDING,
        )
        created = await self._deliveries.create_if_not_duplicate(delivery)
        logger.info(
            "rules_engine_service.delivery_created" if created is not None else "rules_engine_service.duplicate_skipped",
            extra={
                "notification_key": rule_notification_key, "channel": channel.value,
                "triggering_event_id": triggering_event_id, "campaign_id": str(campaign_id) if campaign_id else None,
                "suppressed": suppressed,
            },
        )

    async def _is_suppressed(self, *, user_id: uuid.UUID, preference_tier: PreferenceTier, channel: Channel) -> bool:
        if preference_tier == PreferenceTier.MANDATORY:
            return False
        preference = await self._preferences.get_for_user(user_id)
        if preference is None:
            # No preference row yet -> the same defaults the row would have
            # if created (marketing_opt_in=False, every optional_channels
            # entry True) — see NotificationPreference's docstring.
            return preference_tier == PreferenceTier.MARKETING
        if preference_tier == PreferenceTier.MARKETING:
            return not preference.marketing_opt_in
        # OPTIONAL
        key = _CHANNEL_PREFERENCE_KEY[channel]
        return not preference.optional_channels.get(key, True)
