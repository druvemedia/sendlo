"""GMB-10G: recurring post scheduling — Sendlo-owned; rides on the 10F schedule.

    GmbPostSeries -> GmbPostSeriesOccurrence -> NEW GmbPostGenerationAttempt
        -> owner APPROVAL -> existing one-time GmbPostSchedule (10F)
        -> existing post-schedule worker -> existing 10E publish()

One recurring occurrence = one distinct post attempt; one attempt publishes at most
once. Nothing recurring is ever sent to Google. This module contains NO publishing
logic and never touches the 10F executor: it materializes slots, generates drafts
through the EXISTING generation service, converts an APPROVED draft into an
ordinary 10F schedule, and mirrors the 10F outcome back onto the occurrence.

Owner operations: `create / update / pause / resume / cancel / skip / reads`.
Worker passes (see `post_series_worker`): `mirror_schedules`, `schedule_approved`,
`expire`, `materialize_series`, generation (`run_generation` / `recover_generation`)
and `complete_series`.

Correctness is DB compare-and-swap, never Redis: slot identity is the unique
`(series_id, occurrence_date)`; generation is a `PENDING_GENERATION ->
GENERATING` CAS with a token (and a partial unique index allows only one
SUCCEEDED draft per occurrence); pause / cancel / skip / edit / materialization
serialise on the series row (`SELECT ... FOR UPDATE`) and every occurrence write
is a conditional UPDATE that also re-checks the series is still ACTIVE.

Failure model (a failed occurrence never blocks the next): every terminal
GENERATION_FAILED / FAILED / UNKNOWN occurrence adds to `consecutive_failures`, an
EXPIRED (unapproved) one to `consecutive_unapproved`; a PUBLISHED one resets both.
Reaching the threshold auto-pauses the series (`CONSECUTIVE_FAILURES` /
`NO_APPROVALS`). A missing/expired location resource, a disabled location or a
disconnected account pauses it too — never an automatic rediscovery.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.enums import (
    GmbPostApprovedBy,
    GmbPostAutomationHoldReason,
    GmbPostGenerationBlockReason,
    GmbPostSeriesApprovalMode,
    GmbPostSeriesOccurrenceStatus as O,
    GmbPostSeriesStatus as S,
    GmbPostType,
)
from app.models.gmb_post_series import GmbPostSeries, GmbPostSeriesOccurrence
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_post_generation_attempt_repository import GmbPostGenerationAttemptRepository
from app.repositories.gmb_post_schedule_repository import GmbPostScheduleRepository
from app.repositories.gmb_post_series_repository import GmbPostSeriesRepository
from app.repositories.post_automation_consent_repository import GmbPostAutomationConsentRepository
from app.services.ai.post_validation import validate_structured_cta
from app.services.gmb_post_generation_service import (
    TOPIC_UNRELATED_MESSAGE,
    GenerationBlockedError,
    GmbPostGenerationService,
    topic_recently_judged_unrelated,
)
from app.services.gmb_post_schedule_service import GmbPostScheduleService
from app.services.post_auto_approval import APPROVED as AUTO_APPROVED, try_auto_approve
from app.services.post_automation_service import (
    WITHDRAWAL_SCHEDULE_REASONS,
    automated_approval_still_authorized,
    withdraw_auto_approvals,
)
from app.services.schedule_time import validate_time_zone
from app.services.series_recurrence import (
    FREQ_DAY,
    FREQ_WEEK,
    RecurrencePattern,
    dates_between,
    final_date,
    local_today,
    matches,
    resolve_occurrence,
    validate_pattern,
    weekday_numbers,
)
from app.schemas.post_series import GmbPostSeriesResponse
from app.services.series_idempotency import IdempotencyKeyMismatch, key_hash, request_fingerprint
from sendlo_shared.exceptions import ConflictException, NotFoundException, ValidationException
from sendlo_shared.logging import get_logger
from sendlo_shared.utils import utcnow

logger = get_logger("gmb-service.post_series")


@dataclass(frozen=True)
class SeriesCreateResult:
    """An idempotent create's answer: the response `data` and status — the original ones on a replay."""

    body: dict
    status: int
    replayed: bool


@dataclass(frozen=True)
class _CreateKey:
    hash: str
    fingerprint: str

_PAUSE_MESSAGES = {
    "LOCATION_DISABLED": "This location is not enabled; enable it, then resume",
    "ACCOUNT_DISCONNECTED": "The Google account is not connected; reconnect it, then resume",
    "LOCATION_CONTENT_EXPIRED": (
        "Google Business Profile data for this location has expired; run location discovery again, then resume"
    ),
    "OWNERSHIP_CHANGED": (
        "This series was created by the previous owner of this Google account, so it no longer runs; create a new series"
    ),
}
_NOT_APPROVED_MSG = "The post was not approved before its scheduled time, so it was not published"
# GMB-11F: plain-language messages for generation refused BEFORE any AI call.
_BLOCK_MESSAGES = {
    GmbPostGenerationBlockReason.NO_TOPIC_AVAILABLE.value: (
        "Generation blocked: no topic is available for this Auto series. Add services in Sendlo or "
        "sync services from your Google Business Profile, or edit the series to set a manual topic"
    ),
    GmbPostGenerationBlockReason.TOPIC_UNRELATED.value: (
        "Generation blocked: this series' topic doesn't appear to be related to your business. "
        "Edit the series to choose a topic your customers would expect from your business"
    ),
}
# GMB-12G-1: deterministic block reasons — retrying the same occurrence with the
# same topic can only produce the same verdict, so it fails at once (no retry,
# no further AI call). The breaker still counts it, like any GENERATION_FAILED.
_NO_RETRY_BLOCKS = frozenset({GmbPostGenerationBlockReason.TOPIC_UNRELATED.value})
_WINDOW_MSG = "The slot came too close to its time to generate a draft, so it was skipped"
_TERMINAL_OCC = (
    O.PUBLISHED.value, O.FAILED.value, O.UNKNOWN.value, O.GENERATION_FAILED.value,
    O.EXPIRED.value, O.SKIPPED.value, O.CANCELLED.value, O.MISSED.value,
)


def pattern_from_row(row: GmbPostSeries) -> RecurrencePattern:
    return RecurrencePattern(
        frequency_unit=row.frequency_unit,
        interval=row.interval_count,
        weekdays=tuple(sorted(row.weekdays or ())),
        local_time=row.local_time,
        time_zone=row.time_zone,
        start_date=row.start_date,
        end_date=row.end_date,
        max_occurrences=row.max_occurrences,
    )


def _val(x):
    """Enum -> plain string (request enums arrive from `model_dump`)."""
    return x.value if hasattr(x, "value") else x


def _clean(text: str | None) -> str | None:
    text = (text or "").strip()
    return text or None


def validate_template(*, topic_mode, topic, details, cta_action_type, cta_url) -> tuple[str | None, str | None]:
    """Existing owner-input validators; returns the cleaned `(topic, details)`."""
    topic, details = _clean(topic), _clean(details)
    if topic_mode == "MANUAL" and topic is None:
        raise ValidationException("topic is required when topic_mode is MANUAL")
    if topic_mode == "AUTO" and topic is not None:
        raise ValidationException("topic is only allowed when topic_mode is MANUAL (AUTO rotates services)")
    ok, reason = validate_structured_cta(cta_action_type, cta_url)
    if not ok:
        raise ValidationException(f"Invalid structured CTA ({reason})")
    return topic, details


class GmbPostSeriesService:
    def __init__(
        self,
        *,
        db: AsyncSession,
        settings: Settings,
        series_repo: GmbPostSeriesRepository,
        attempt_repo: GmbPostGenerationAttemptRepository,
        location_repo: GmbLocationRepository,
        account_repo: GmbAccountRepository,
        context_repo: BusinessContextRepository,
        schedule_repo: GmbPostScheduleRepository,
        schedule_service: GmbPostScheduleService | None = None,
        generation_service: GmbPostGenerationService | None = None,
        image_store=None,
    ) -> None:
        self._db = db
        self._settings = settings
        self._series = series_repo
        self._attempts = attempt_repo
        self._locations = location_repo
        self._accounts = account_repo
        self._contexts = context_repo
        self._schedule_repo = schedule_repo
        self._schedule_service = schedule_service
        self._generation = generation_service
        # GMB-12H-2: media-eligibility check of the auto-approval gate (worker only).
        self._image_store = image_store

    # ================================================================ helpers
    def _generation_lead(self) -> timedelta:
        return timedelta(seconds=self._settings.gmb_post_series_min_generation_lead_seconds)

    def _schedule_lead(self) -> timedelta:
        return timedelta(seconds=self._settings.gmb_post_schedule_min_lead_seconds)

    async def _eligibility(self, location, series=None) -> tuple[str | None, object | None]:
        """`(pause_reason, account)`: why a series cannot run right now, else None."""
        if location is None or not location.enabled:
            return "LOCATION_DISABLED", None
        account = await self._accounts.get_by_id(location.gmb_account_id)
        if account is None or not account.connected:
            return "ACCOUNT_DISCONNECTED", None
        if series is not None and series.created_by_user_id != account.user_id:
            # Task 9B: a series created by the account's previous owner (one left over from before Task 9 cancelled
            # them at the transfer) never generates, schedules or publishes for the new owner. It is paused, not
            # deleted; whether the new owner may take it over is an owner decision.
            return "OWNERSHIP_CHANGED", None
        if location.google_location_resource is None:
            return "LOCATION_CONTENT_EXPIRED", account
        return None, account

    async def _owned_series(self, user_id: uuid.UUID, series_id: uuid.UUID, *, for_update: bool = False):
        series = await self._series.get_series(series_id, for_update=for_update)
        if series is None:
            raise NotFoundException("Post series not found")
        location = await self._locations.get_owned_by_user(
            location_id=series.gmb_location_id, user_id=user_id, now=utcnow()
        )
        if location is None:  # not the caller's location (or gone): indistinguishable from "not found"
            raise NotFoundException("Post series not found")
        return series, location

    # ============================================================== owner: create
    async def create(self, *, user_id: uuid.UUID, location_id: uuid.UUID, data: dict) -> GmbPostSeries:
        """Create WITHOUT an `Idempotency-Key` — unchanged behaviour, and NO duplicate protection:
        a client that resends after a lost reply may create a second series."""
        return await self._create(user_id=user_id, location_id=location_id, data=data, key=None)

    async def create_idempotent(
        self, *, user_id: uuid.UUID, location_id: uuid.UUID, data: dict, idempotency_key: str
    ) -> SeriesCreateResult:
        """Create with an `Idempotency-Key` (already validated by `validate_key`). The first
        request with a key creates the series and records it in the SAME transaction; a later one
        with the same key and the same request replays that original response (same series id) and
        creates nothing; the same key with a different request is `IdempotencyKeyMismatch` (409).
        Only a COMMITTED create is ever recorded — a refused or rolled-back one leaves the key unused."""
        key = _CreateKey(hash=key_hash(idempotency_key), fingerprint=request_fingerprint(data))
        return await self._create(user_id=user_id, location_id=location_id, data=data, key=key)

    async def _replay(self, user_id: uuid.UUID, location_id: uuid.UUID, key: "_CreateKey") -> SeriesCreateResult | None:
        record = await self._series.get_create_key(user_id=user_id, location_id=location_id, key_hash=key.hash)
        if record is None:
            return None
        if record.request_fingerprint != key.fingerprint:
            raise IdempotencyKeyMismatch()
        return SeriesCreateResult(body=record.response_body, status=record.response_status, replayed=True)

    async def _create(self, *, user_id: uuid.UUID, location_id: uuid.UUID, data: dict, key: "_CreateKey | None"):
        # Ownership is checked on EVERY request, replays included: a key never reveals another
        # owner's series (and the record's scope includes the user and the location anyway).
        location = await self._locations.get_owned_by_user(location_id=location_id, user_id=user_id, now=utcnow())
        if location is None:
            raise NotFoundException("Google Business Profile location not found")
        # A plain value, not `location.id`: a rollback below expires every loaded instance (even with
        # `expire_on_commit=False`), and touching an expired attribute in an async session is a lazy
        # load that fails (`MissingGreenlet`) — exactly where the race path re-reads the winner.
        owned_location_id = location.id
        # A replay answers BEFORE any validation: the original request was valid when it ran, and
        # re-validating now (a start date since passed, the cap reached by this very series, a
        # location since disabled) would wrongly refuse a request that already succeeded.
        if key is not None and (replay := await self._replay(user_id, owned_location_id, key)) is not None:
            return replay
        reason, _account = await self._eligibility(location)
        if reason:
            raise ConflictException(_PAUSE_MESSAGES[reason])

        zone = data.get("time_zone")
        if zone is None:
            context = await self._contexts.get_by_location_id(location.id)
            zone = context.time_zone if context else None
            if not zone:
                raise ValidationException("time_zone is required: no default timezone is set for this location")
        validate_time_zone(zone)

        weekdays = weekday_numbers(data.get("weekdays") or [])
        pattern = RecurrencePattern(
            frequency_unit=data["frequency_unit"], interval=data["interval"], weekdays=weekdays,
            local_time=data["local_time"], time_zone=zone, start_date=data["start_date"],
            end_date=data.get("end_date"), max_occurrences=data.get("max_occurrences"),
        )
        validate_pattern(pattern, today=local_today(await self._series.db_now(), zone))

        tpl = data.get("template") or {}
        mode = tpl.get("topic_mode", "AUTO")
        cta_action = _val(tpl.get("cta_action_type"))
        topic, details = validate_template(
            topic_mode=mode, topic=tpl.get("topic"), details=tpl.get("details"),
            cta_action_type=cta_action, cta_url=tpl.get("cta_url"),
        )
        await self._refuse_known_unrelated_topic(location.id, mode, topic)
        approval_mode = await self._validated_approval_mode(location.id, data.get("approval_mode"))

        # Atomic active-series cap: the count is only meaningful under this row lock.
        await self._series.lock_location(location.id)
        if key is not None:
            # Under the location lock: a concurrent request with the same key that committed while
            # this one was validating is seen here (each statement reads the latest committed data),
            # so it is replayed instead of creating a second series.
            try:
                replay = await self._replay(user_id, owned_location_id, key)
            except IdempotencyKeyMismatch:
                await self._db.rollback()
                raise
            if replay is not None:
                await self._db.rollback()  # nothing was written; releases the lock
                return replay
        limit = self._settings.gmb_post_series_active_limit_per_location
        if await self._series.count_active_for_location(location.id) >= limit:
            raise ConflictException(f"A location can have at most {limit} active recurring series; pause or cancel one first")

        row = await self._series.insert_series(
            gmb_location_id=location.id, created_by_user_id=user_id,
            frequency_unit=pattern.frequency_unit, interval_count=pattern.interval,
            weekdays=list(weekdays) if weekdays else None, local_time=pattern.local_time, time_zone=zone,
            start_date=pattern.start_date, end_date=pattern.end_date, max_occurrences=pattern.max_occurrences,
            topic_mode=mode, topic=topic, details=details, cta_text=_clean(tpl.get("cta_text")),
            cta_action_type=cta_action, cta_url=tpl.get("cta_url"), approval_mode=approval_mode,
        )
        result: SeriesCreateResult | None = None
        if key is not None:
            await self._db.refresh(row)  # server-default timestamps, so the stored body is the real response
            body = GmbPostSeriesResponse.from_row(row).model_dump(mode="json")
            try:
                # Same transaction as the series: both commit together or neither does.
                await self._series.insert_create_key(
                    user_id=user_id, gmb_location_id=owned_location_id, key_hash=key.hash, request_fingerprint=key.fingerprint,
                    series_id=row.id, response_status=200, response_body=body,
                )
            except IntegrityError:
                # The unique scope index caught a concurrent winner the lock did not (defence in
                # depth — e.g. under REPEATABLE READ, where the re-check above reads the transaction's
                # old snapshot): roll back this request's series FIRST, then read the committed winner
                # in a fresh transaction and answer as it (or 409 on a different body).
                await self._db.rollback()
                replay = await self._replay(user_id, owned_location_id, key)
                if replay is not None:
                    return replay
                raise ConflictException("This request is already being processed; retry it with the same Idempotency-Key")
            result = SeriesCreateResult(body=body, status=200, replayed=False)
        await self._db.commit()
        logger.info(
            "gmb_post_series.created",
            extra={"series_id": str(row.id), "location_id": str(location.id), "idempotent": key is not None},
        )
        return result if result is not None else row

    # ============================================================== owner: reads
    async def get(self, *, user_id: uuid.UUID, series_id: uuid.UUID) -> GmbPostSeries:
        series, _ = await self._owned_series(user_id, series_id)
        return series

    async def list_for_location(self, *, user_id: uuid.UUID, location_id: uuid.UUID, offset: int, limit: int):
        location = await self._locations.get_owned_by_user(location_id=location_id, user_id=user_id, now=utcnow())
        if location is None:
            raise NotFoundException("Google Business Profile location not found")
        return await self._series.list_for_location(location.id, offset=offset, limit=limit)

    async def list_occurrences(self, *, user_id: uuid.UUID, series_id: uuid.UUID, offset: int, limit: int, status: str | None = None):
        await self._owned_series(user_id, series_id)
        return await self._series.list_for_series(series_id, offset=offset, limit=limit, status=status)

    async def refs_for_posts(self, post_ids: list[uuid.UUID]) -> dict[uuid.UUID, GmbPostSeriesOccurrence]:
        return await self._series.occurrences_for_posts(post_ids)

    async def series_refs_for_posts(self, post_ids: list[uuid.UUID]) -> dict[uuid.UUID, tuple[GmbPostSeriesOccurrence, str]]:
        """GMB-C2-3: `post_id -> (occurrence, parent series status)`, one query per page."""
        return await self._series.occurrence_refs_for_posts(post_ids)

    # ============================================================== owner: update
    async def _validated_approval_mode(self, location_id: uuid.UUID, value) -> str:
        """GMB-12H-2: AUTO only while the location has an active, current post
        automation consent (the location mode / global flag are re-checked at
        approval time, so a series may be AUTO while those are temporarily off)."""
        mode = _val(value) or GmbPostSeriesApprovalMode.MANUAL.value
        if mode == GmbPostSeriesApprovalMode.AUTO.value:
            if await GmbPostAutomationConsentRepository(self._db).get_active(location_id) is None:
                raise ConflictException(
                    "Grant post automation consent for this location before turning on automatic approval for a series"
                )
        return mode

    async def _refuse_known_unrelated_topic(self, location_id: uuid.UUID, mode: str, topic: str | None) -> None:
        """GMB-12G-1: a MANUAL series topic the model already judged unrelated at this
        location is refused at create/edit. A new topic is never judged here (no AI
        call); it is judged at its first occurrence's generation."""
        if mode == "MANUAL" and await topic_recently_judged_unrelated(
            self._attempts, self._settings, location_id=location_id, topic=topic
        ):
            raise GenerationBlockedError(
                TOPIC_UNRELATED_MESSAGE, block_reason=GmbPostGenerationBlockReason.TOPIC_UNRELATED
            )

    async def update(self, *, user_id: uuid.UUID, series_id: uuid.UUID, version: int, changes: dict) -> GmbPostSeries:
        series, _location = await self._owned_series(user_id, series_id, for_update=True)
        if series.status != S.ACTIVE.value:
            raise ConflictException(f"Only an active series can be edited (this one is {series.status.lower()})")
        _was_auto = series.approval_mode == GmbPostSeriesApprovalMode.AUTO.value
        if series.version != version:
            raise ConflictException("The series was changed by someone else; reload it and try again")

        old = pattern_from_row(series)
        fields = dict(
            frequency_unit=changes.get("frequency_unit", old.frequency_unit),
            interval=changes.get("interval", old.interval),
            local_time=changes.get("local_time", old.local_time),
            time_zone=changes.get("time_zone", old.time_zone),
        )
        if "weekdays" in changes:
            weekdays = weekday_numbers(changes["weekdays"] or [])
        elif fields["frequency_unit"] == FREQ_DAY:
            weekdays = ()
        else:
            weekdays = old.weekdays
        end_date, max_occ = old.end_date, old.max_occurrences
        if "end_date" in changes:
            end_date = changes["end_date"]
            if end_date is not None and "max_occurrences" not in changes:
                max_occ = None
        if "max_occurrences" in changes:
            max_occ = changes["max_occurrences"]
            if max_occ is not None and "end_date" not in changes:
                end_date = None
        new = RecurrencePattern(weekdays=weekdays, end_date=end_date, max_occurrences=max_occ, start_date=old.start_date, **fields)
        validate_pattern(new)  # `start_date` is immutable and already validated at creation
        if new.time_zone != old.time_zone:
            validate_time_zone(new.time_zone)

        tpl = changes.get("template") or {}
        mode = tpl.get("topic_mode", series.topic_mode)
        topic = tpl["topic"] if "topic" in tpl else (series.topic if mode == "MANUAL" else None)
        details = tpl["details"] if "details" in tpl else series.details
        cta_action = _val(tpl["cta_action_type"]) if "cta_action_type" in tpl else series.cta_action_type
        cta_url = tpl["cta_url"] if "cta_url" in tpl else series.cta_url
        topic, details = validate_template(topic_mode=mode, topic=topic, details=details, cta_action_type=cta_action, cta_url=cta_url)
        if (mode, topic) != (series.topic_mode, series.topic):  # editing other fields never re-judges the topic
            await self._refuse_known_unrelated_topic(series.gmb_location_id, mode, topic)

        approval_mode = series.approval_mode
        if changes.get("approval_mode") is not None:
            approval_mode = await self._validated_approval_mode(series.gmb_location_id, changes["approval_mode"])

        pattern_changed = new != old
        values = dict(
            frequency_unit=new.frequency_unit, interval_count=new.interval, weekdays=list(new.weekdays) or None,
            local_time=new.local_time, time_zone=new.time_zone, end_date=new.end_date, max_occurrences=new.max_occurrences,
            topic_mode=mode, topic=topic, details=details,
            cta_text=_clean(tpl["cta_text"]) if "cta_text" in tpl else series.cta_text,
            cta_action_type=cta_action, cta_url=cta_url, approval_mode=approval_mode,
        )
        ok = await self._series.cas_edit_series(series.id, expected_version=version, values=values, bump_pattern=pattern_changed)
        if not ok:  # cannot happen under the row lock; defence in depth
            raise ConflictException("The series was changed by someone else; reload it and try again")
        row = await self._series.get_series(series.id)
        if pattern_changed:
            await self._rederive_future(row)
        if _was_auto and approval_mode == GmbPostSeriesApprovalMode.MANUAL.value:
            # GMB-12H-2: switching to MANUAL returns pending system approvals of
            # this series to the owner (same withdrawal as a revocation).
            await withdraw_auto_approvals(
                self._db, location_id=series.gmb_location_id,
                reason=GmbPostAutomationHoldReason.SERIES_MANUAL.value, series_id=series.id,
            )
        await self._db.commit()
        logger.info("gmb_post_series.updated", extra={"series_id": str(series.id), "pattern_changed": pattern_changed})
        return row

    async def _rederive_future(self, series: GmbPostSeries) -> None:
        """A PATTERN edit: future, not-yet-publishing occurrences follow the new
        pattern. A slot whose date still matches is rewritten IN PLACE (its draft
        is kept; a scheduled one has its schedule cancelled and returns to
        AWAITING_APPROVAL, after which the approved-post backstop re-schedules it at
        the new time). A slot that no longer matches is deleted (no content yet) or
        CANCELLED (`PATTERN_CHANGED`). New-pattern slots are materialized by the
        worker. PUBLISHING / terminal occurrences are never touched."""
        pattern = pattern_from_row(series)
        now = await self._series.db_now()
        for occ in await self._series.list_open_for_series(series.id):
            if occ.status == O.PUBLISHING.value or occ.scheduled_for <= now:
                continue
            still_a_slot = occ.occurrence_date in dates_between(pattern, occ.occurrence_date, occ.occurrence_date)
            if still_a_slot:
                r = resolve_occurrence(pattern.local_time, pattern.time_zone, occ.occurrence_date)
                values = dict(scheduled_local=r.local, scheduled_for=r.instant_utc, time_zone=pattern.time_zone,
                              dst_adjusted=r.dst_adjusted, pattern_version=series.pattern_version)
                if occ.status == O.SCHEDULED.value:
                    if await self._schedule_repo.cancel_scheduled_for_post(occ.post_id, reason="SERIES_EDITED") == "publishing":
                        continue
                    values.update(status=O.AWAITING_APPROVAL.value, schedule_id=None)
                await self._series.cas_occurrence(occ.id, from_statuses=(occ.status,), values=values)
            else:
                if occ.status == O.PENDING_GENERATION.value and occ.post_id is None:
                    await self._series.delete_slot_without_content(occ.id)
                    continue
                if occ.status == O.SCHEDULED.value and occ.post_id is not None:
                    if await self._schedule_repo.cancel_scheduled_for_post(occ.post_id, reason="SERIES_EDITED") == "publishing":
                        continue
                await self._series.cas_occurrence(
                    occ.id, from_statuses=(occ.status,),
                    values=dict(status=O.CANCELLED.value, failure_reason="PATTERN_CHANGED", generation_lock_token=None),
                )

    # ================================================ pause / resume / cancel / skip
    async def _cancel_future(self, series_id: uuid.UUID, *, reason: str) -> int:
        """Future occurrences that are not PUBLISHING become CANCELLED (their 10F
        schedules cancelled through the existing CAS). A generation in flight loses
        its claim token, so its finalisation fails and the draft is discarded.

        The open rows are LOCKED for the rest of the caller's transaction (the series
        row is already locked: lock order series -> occurrences, as everywhere): a
        `claim_generation` committing between this read and the CAS below would
        otherwise leave a GENERATING slot behind in a paused/cancelled series."""
        count = 0
        for occ in await self._series.list_open_for_series(series_id, lock=True):
            if occ.status == O.PUBLISHING.value:
                continue
            if occ.status == O.SCHEDULED.value and occ.post_id is not None:
                if await self._schedule_repo.cancel_scheduled_for_post(occ.post_id, reason=reason) == "publishing":
                    continue
            if await self._series.cas_occurrence(
                occ.id, from_statuses=(occ.status,),
                values=dict(status=O.CANCELLED.value, failure_reason=reason, generation_lock_token=None),
            ):
                count += 1
        return count

    async def _pause_locked(self, series: GmbPostSeries, *, reason: str) -> bool:
        ok = await self._series.cas_series_status(
            series.id, from_statuses=(S.ACTIVE.value,),
            values=dict(status=S.PAUSED.value, paused_reason=reason, paused_at=func.now()),
        )
        if ok:
            await self._cancel_future(series.id, reason="SERIES_PAUSED")
        return ok

    async def pause(self, *, user_id: uuid.UUID, series_id: uuid.UUID) -> GmbPostSeries:
        series, _ = await self._owned_series(user_id, series_id, for_update=True)
        if series.status == S.PAUSED.value:
            return series
        if series.status != S.ACTIVE.value:
            raise ConflictException(f"A {series.status.lower()} series cannot be paused")
        await self._pause_locked(series, reason="OWNER")
        await self._db.commit()
        return await self._series.get_series(series.id)

    async def system_pause(self, series_id: uuid.UUID, reason: str) -> bool:
        """Breaker / eligibility auto-pause (no owner context)."""
        series = await self._series.get_series(series_id, for_update=True)
        if series is None or series.status != S.ACTIVE.value:
            await self._db.commit()
            return False
        ok = await self._pause_locked(series, reason=reason)
        await self._db.commit()
        logger.warning("gmb_post_series.auto_paused", extra={"series_id": str(series_id), "reason": reason})
        return ok

    async def resume(self, *, user_id: uuid.UUID, series_id: uuid.UUID) -> GmbPostSeries:
        series, location = await self._owned_series(user_id, series_id, for_update=True)
        if series.status == S.ACTIVE.value:
            return series
        if series.status != S.PAUSED.value:
            raise ConflictException(f"A {series.status.lower()} series cannot be resumed; create a new series")
        reason, _account = await self._eligibility(location, series)
        if reason:  # system pause reasons must be resolved first
            raise ConflictException(_PAUSE_MESSAGES[reason])
        await self._series.lock_location(location.id)
        limit = self._settings.gmb_post_series_active_limit_per_location
        if await self._series.count_active_for_location(location.id) >= limit:
            raise ConflictException(f"A location can have at most {limit} active recurring series; pause or cancel one first")
        ok = await self._series.cas_series_status(
            series.id, from_statuses=(S.PAUSED.value,),
            values=dict(status=S.ACTIVE.value, paused_reason=None, paused_at=None, consecutive_failures=0,
                        consecutive_unapproved=0, next_materialize_at=None),
        )
        if not ok:
            raise ConflictException("The series was changed by someone else; reload it and try again")
        # No backfill: only slots still safely in the FUTURE come back; the rest of the
        # horizon is materialized by the worker from "now" on the ORIGINAL anchor.
        await self._series.revive_paused(series.id, pattern_version=series.pattern_version, min_lead=self._generation_lead())
        await self._db.commit()
        return await self._series.get_series(series.id)

    async def cancel(self, *, user_id: uuid.UUID, series_id: uuid.UUID) -> GmbPostSeries:
        series, _ = await self._owned_series(user_id, series_id, for_update=True)
        if series.status == S.CANCELLED.value:
            return series
        if series.status == S.COMPLETED.value:
            raise ConflictException("A completed series cannot be cancelled")
        await self._series.cas_series_status(
            series.id, from_statuses=(S.ACTIVE.value, S.PAUSED.value),
            values=dict(status=S.CANCELLED.value, cancelled_at=func.now()),
        )
        await self._cancel_future(series.id, reason="SERIES_CANCELLED")
        await self._db.commit()
        return await self._series.get_series(series.id)

    async def on_post_discarded(self, *, user_id: uuid.UUID, post_id: uuid.UUID) -> None:
        """POST-MGMT-2: a discarded series draft gives up its slot. An active
        occurrence (awaiting approval or scheduled) is skipped through `skip`, so it
        ends as an owner skip instead of later expiring (which would count towards
        the series breaker). An ended occurrence is left alone. Never raises into
        the already-committed discard: a conflict is logged.

        GMB-C2-2/B1: the slot is also found through the draft's own
        `series_occurrence_id`, i.e. before the worker linked it. Such a slot can still
        be PENDING_GENERATION or GENERATING: it is skipped too (both are states `skip`
        already allows), otherwise the worker would link — or, through
        `draft_for_occurrence`, re-link — the discarded draft and the slot would expire
        unapproved. A slot cancelled by a PAUSE is already ended; `revive_paused` keeps it
        from coming back for a discarded draft."""
        occ = (await self.refs_for_posts([post_id])).get(post_id)
        if occ is None or occ.status not in (
            O.AWAITING_APPROVAL.value, O.SCHEDULED.value, O.GENERATING.value, O.PENDING_GENERATION.value,
        ):
            return
        try:
            await self.skip(user_id=user_id, series_id=occ.series_id, occurrence_id=occ.id)
        except (ConflictException, NotFoundException):
            await self._db.rollback()
            logger.warning("gmb_post_series.discard_skip_failed", extra={"occurrence_id": str(occ.id)})

    async def skip(self, *, user_id: uuid.UUID, series_id: uuid.UUID, occurrence_id: uuid.UUID) -> GmbPostSeriesOccurrence:
        await self._owned_series(user_id, series_id)
        for _ in range(3):
            occ = await self._series.get_occurrence(occurrence_id)
            if occ is None or occ.series_id != series_id:
                raise NotFoundException("Occurrence not found")
            st = occ.status
            if st == O.SKIPPED.value:
                return occ  # idempotent
            if st == O.PUBLISHING.value:
                raise ConflictException("This occurrence is being published right now and cannot be skipped")
            if st == O.PUBLISHED.value:
                raise ConflictException("This occurrence has already been published")
            if st not in (O.PENDING_GENERATION.value, O.GENERATING.value, O.AWAITING_APPROVAL.value, O.SCHEDULED.value):
                raise ConflictException(f"This occurrence has already ended ({st.lower()}) and cannot be skipped")
            if st == O.SCHEDULED.value and occ.post_id is not None:
                if await self._schedule_repo.cancel_scheduled_for_post(occ.post_id, reason="OCCURRENCE_SKIPPED") == "publishing":
                    raise ConflictException("This occurrence is being published right now and cannot be skipped")
            if await self._series.cas_occurrence(
                occ.id, from_statuses=(st,),
                values=dict(status=O.SKIPPED.value, failure_reason="OWNER_SKIPPED", generation_lock_token=None),
            ):
                await self._db.commit()
                return await self._series.get_occurrence(occ.id)
            await self._db.rollback()  # the status moved under us: re-read and decide again
        raise ConflictException("This occurrence changed while skipping; reload it and try again")

    # ========================================================== approval -> schedule
    async def on_post_approved(self, post_id: uuid.UUID) -> str:
        """Called right AFTER the existing approve committed. Never raises into the
        approval: a failure is swallowed here and the worker backstop retries."""
        try:
            occ = await self._series.get_by_post_id(post_id)
            if occ is None:
                return "not_a_series_post"
            return await self.schedule_occurrence(occ.id)
        except Exception:  # noqa: BLE001 - approval already succeeded; the backstop will retry
            logger.exception("gmb_post_series.approval_hook_failed", extra={"post_id": str(post_id)})
            try:
                await self._db.rollback()
            except Exception:  # noqa: BLE001
                pass
            return "hook_failed"

    async def schedule_occurrence(self, occ_id: uuid.UUID) -> str:
        """Idempotent: converts an APPROVED occurrence draft into its ONE 10F
        schedule (the occurrence's own `scheduled_local` + `time_zone`; the time is
        never recalculated here). Used by the approval hook and the worker backstop."""
        if self._schedule_service is None:  # pragma: no cover - construction error
            raise RuntimeError("schedule service is required")
        occ = await self._series.get_occurrence(occ_id)
        if occ is None or occ.status != O.AWAITING_APPROVAL.value or occ.schedule_id is not None:
            return "noop"
        series = await self._series.get_series(occ.series_id)
        if series is None or series.status != S.ACTIVE.value:
            return "series_inactive"
        post = await self._attempts.get_by_id(occ.post_id)
        if post is None or post.workflow_status != "APPROVED":
            return "not_approved"
        if post.approved_by == GmbPostApprovedBy.AUTOMATION_RULE.value:
            # GMB-12H-2: a system approval is scheduled only while it is still
            # authorized (covers the crash-after-approval backstop racing a revoke).
            withdrawn = await automated_approval_still_authorized(self._db, post, settings=self._settings)
            if withdrawn is not None:
                await withdraw_auto_approvals(
                    self._db, location_id=post.gmb_location_id, reason=withdrawn, post_id=post.id
                )
                await self._db.commit()
                logger.info("post_auto_approval_withdrawn", extra={"post_id": str(post.id), "reason": withdrawn})
                return "automation_withdrawn"
        location = await self._locations.get_by_id(occ.gmb_location_id, now=utcnow())
        reason, account = await self._eligibility(location, series)
        if reason:
            await self._db.commit()
            await self.system_pause(series.id, reason)
            return "paused"

        now = await self._series.db_now()
        if occ.scheduled_for < now + self._schedule_lead():
            if await self._series.cas_occurrence(
                occ.id, from_statuses=(O.AWAITING_APPROVAL.value,),
                values=dict(status=O.EXPIRED.value, failure_reason="APPROVED_TOO_LATE", failure_message=_NOT_APPROVED_MSG),
            ):
                await self._db.commit()
                await self._record_outcome(series.id, unapproved=True)
            return "expired"

        try:
            sched = await self._schedule_service.create(
                user_id=account.user_id, post_id=post.id, scheduled_for_local=occ.scheduled_local, time_zone=occ.time_zone
            )
        except ConflictException as exc:
            text = str(exc.message)
            if "already has an active schedule" in text:
                sched = await self._schedule_repo.get_active_for_post(post.id)  # adopt an identical existing one
                if sched is None or sched.scheduled_for != occ.scheduled_for:
                    return "conflict"
            elif "already in progress" in text:
                return "busy"  # transient: the backstop retries
            else:
                return await self._fail_occurrence(occ, "SCHEDULE_REJECTED", text)
        except ValidationException as exc:
            return await self._fail_occurrence(occ, "SCHEDULE_REJECTED", str(exc.message))

        if sched.scheduled_for != occ.scheduled_for:  # defence in depth: never publish at another time
            await self._schedule_repo.cancel_scheduled_for_post(post.id, reason="SERIES_TIME_MISMATCH")
            await self._db.commit()
            return await self._fail_occurrence(occ, "SCHEDULE_TIME_MISMATCH", "The schedule time did not match the slot")
        won = await self._series.cas_occurrence(
            occ.id, from_statuses=(O.AWAITING_APPROVAL.value,), series_active=True, where_schedule_null=True,
            values=dict(status=O.SCHEDULED.value, schedule_id=sched.id, failure_reason=None, failure_message=None),
        )
        if not won:  # paused / cancelled / skipped meanwhile: do not leave a live schedule behind
            await self._schedule_repo.cancel_scheduled_for_post(post.id, reason="SERIES_INACTIVE")
            await self._db.commit()
            return "raced"
        await self._db.commit()
        return "scheduled"

    async def _fail_occurrence(self, occ: GmbPostSeriesOccurrence, reason: str, message: str) -> str:
        if await self._series.cas_occurrence(
            occ.id, from_statuses=(O.AWAITING_APPROVAL.value,),
            values=dict(status=O.FAILED.value, failure_reason=reason, failure_message=message[:1000]),
        ):
            await self._db.commit()
            await self._record_outcome(occ.series_id, failure=True)
        return "failed"

    # ================================================================= breaker
    async def _record_outcome(self, series_id: uuid.UUID, *, success=False, failure=False, unapproved=False) -> None:
        """Exactly-once per occurrence transition (callers only call it after their
        own CAS won). Trips the breaker at the threshold."""
        if success:
            result = await self._series.bump_counters(series_id, reset_failures=True, reset_unapproved=True)
        elif failure:
            result = await self._series.bump_counters(series_id, failures=1, reset_unapproved=True)
        else:
            result = await self._series.bump_counters(series_id, unapproved=1)
        await self._db.commit()
        if result is None:
            return
        status, failures, unapproved_count = result
        threshold = self._settings.gmb_post_series_breaker_threshold
        if status == S.ACTIVE.value and failures >= threshold:
            await self.system_pause(series_id, "CONSECUTIVE_FAILURES")
        elif status == S.ACTIVE.value and unapproved_count >= threshold:
            await self.system_pause(series_id, "NO_APPROVALS")

    # ============================================================ worker: mirror
    async def mirror_schedules(self, *, limit: int) -> int:
        """Mirrors the 10F schedule status onto each occurrence — the 10F
        transitions themselves are never duplicated here."""
        done = 0
        for row in await self._series.list_schedule_mismatches(limit=limit):
            (occ_id, series_id, occ_status, _post_id, sched_status, s_reason, s_message, _s_pub, post_status, post_published) = row
            handled = await self._mirror_one(occ_id, series_id, occ_status, sched_status, s_reason, s_message, post_status)
            done += 1 if handled else 0
        for occ_id, series_id, _pub in await self._series.list_manually_published(limit=limit):
            if await self._series.cas_occurrence(
                occ_id, from_statuses=(O.AWAITING_APPROVAL.value,),
                values=dict(status=O.PUBLISHED.value, failure_reason="PUBLISHED_EARLY", failure_message="Published manually before its slot"),
            ):
                await self._db.commit()
                await self._record_outcome(series_id, success=True)
                done += 1
        await self._db.commit()
        return done

    async def _mirror_one(self, occ_id, series_id, occ_status, sched_status, s_reason, s_message, post_status) -> bool:
        frm = (occ_status,)
        cas = lambda **v: self._series.cas_occurrence(occ_id, from_statuses=frm, values=v)  # noqa: E731
        outcome = None  # "success" | "failure" | None
        pause_reason = None
        if sched_status == "SCHEDULED":
            won = await cas(status=O.SCHEDULED.value)
        elif sched_status == "PUBLISHING":
            won = await cas(status=O.PUBLISHING.value)
        elif sched_status == "PUBLISHED":
            won, outcome = await cas(status=O.PUBLISHED.value, failure_reason=None, failure_message=None), "success"
        elif sched_status == "FAILED":
            won = await cas(status=O.FAILED.value, failure_reason=s_reason, failure_message=s_message)
            # GMB-12H-2: a fire-time CONSENT_REVOKED / AUTOMATION_DISABLED is a deliberate
            # administrative withdrawal, not a publication failure — it never feeds the breaker.
            outcome = None if s_reason in WITHDRAWAL_SCHEDULE_REASONS else "failure"
            pause_reason = s_reason if s_reason in _PAUSE_MESSAGES else None
        elif sched_status == "UNKNOWN":
            won, outcome = await cas(status=O.UNKNOWN.value, failure_reason=s_reason, failure_message=s_message), "failure"
        elif sched_status == "MISSED":
            won = await cas(status=O.MISSED.value, failure_reason=s_reason, failure_message=s_message)
        elif sched_status == "CANCELLED":
            if post_status == "PUBLISHED" and s_reason in ("SUPERSEDED", "POST_ALREADY_PUBLISHED"):
                won, outcome = await cas(status=O.PUBLISHED.value, failure_reason="PUBLISHED_EARLY", failure_message=s_message), "success"
            elif s_reason == "POST_EDITED" or s_reason in WITHDRAWAL_SCHEDULE_REASONS:
                # the owner edited it, or (GMB-12H-2) a system approval was withdrawn:
                # back to draft review; an owner approval reschedules it
                won = await cas(status=O.AWAITING_APPROVAL.value, schedule_id=None, failure_reason=None, failure_message=None)
            elif s_reason == "OWNER_CANCELLED":
                won = await cas(status=O.SKIPPED.value, failure_reason="OWNER_CANCELLED", failure_message=s_message)
            else:
                won = await cas(status=O.CANCELLED.value, failure_reason=s_reason, failure_message=s_message)
        else:  # pragma: no cover - every 10F status is handled above
            return False
        await self._db.commit()
        if won and outcome == "success":
            await self._record_outcome(series_id, success=True)
        elif won and outcome == "failure":
            await self._record_outcome(series_id, failure=True)
        if won and pause_reason:
            await self.system_pause(series_id, pause_reason)
        return bool(won)

    async def schedule_approved(self, *, limit: int, exclude_location_ids: set[uuid.UUID] | None = None) -> int:
        """Idempotent backstop: APPROVED occurrence draft without a schedule."""
        done = 0
        for occ_id in await self._series.list_approved_unscheduled(limit=limit, exclude_location_ids=exclude_location_ids):
            try:
                if await self.schedule_occurrence(occ_id) in ("scheduled", "failed", "expired", "paused"):
                    done += 1
            except Exception:  # noqa: BLE001 - one bad occurrence must not stop the pass
                logger.exception("gmb_post_series.backstop_failed", extra={"occurrence_id": str(occ_id)})
                await self._db.rollback()
        return done

    async def expire(self) -> int:
        sids = await self._series.expire_unapproved(min_lead=self._schedule_lead(), message=_NOT_APPROVED_MSG)
        window = await self._series.expire_generation_window(min_lead=self._generation_lead(), message=_WINDOW_MSG)
        await self._db.commit()
        for sid in sids:
            await self._record_outcome(sid, unapproved=True)
        return len(sids) + window

    # ============================================================ worker: materialize
    async def materialize_series(self, series_id: uuid.UUID) -> int:
        s = self._settings
        series = await self._series.get_series(series_id, for_update=True)  # serialises with edit / pause / cancel
        if series is None or series.status != S.ACTIVE.value:
            await self._db.commit()
            return 0
        location = await self._locations.get_by_id(series.gmb_location_id, now=utcnow())
        reason, _account = await self._eligibility(location, series)
        if reason:
            await self._pause_locked(series, reason=reason)
            await self._db.commit()
            logger.warning("gmb_post_series.auto_paused", extra={"series_id": str(series_id), "reason": reason})
            return 0

        now = await self._series.db_now()
        pattern = pattern_from_row(series)
        horizon_end = now + timedelta(days=s.gmb_post_series_horizon_days)
        if location.google_content_expires_at is not None:
            horizon_end = min(
                horizon_end, location.google_content_expires_at - timedelta(seconds=s.gmb_post_schedule_location_expiry_margin_seconds)
            )
        earliest = now + self._generation_lead()
        rescan = timedelta(seconds=s.gmb_post_series_rescan_seconds)
        if horizon_end <= earliest:
            await self._series.touch_materialized(series.id, through=None, rescan=rescan)
            await self._db.commit()
            return 0

        d_from, d_to = local_today(earliest, pattern.time_zone), local_today(horizon_end, pattern.time_zone)
        existing = await self._series.existing_dates(series.id, from_date=d_from)
        allow = s.gmb_post_series_max_open_occurrences - await self._series.open_count(series.id)
        rows: list[dict] = []
        for d in dates_between(pattern, d_from, d_to):
            if len(rows) >= max(allow, 0):
                break
            if d in existing:
                continue
            r = resolve_occurrence(pattern.local_time, pattern.time_zone, d)
            if not (earliest <= r.instant_utc <= horizon_end):
                continue
            rows.append(dict(
                id=uuid.uuid4(), series_id=series.id, gmb_location_id=series.gmb_location_id, occurrence_date=d,
                scheduled_local=r.local, scheduled_for=r.instant_utc, time_zone=pattern.time_zone,
                dst_adjusted=r.dst_adjusted, status=O.PENDING_GENERATION.value, pattern_version=series.pattern_version,
                generation_attempts=0,
            ))
        created = await self._series.insert_slots(rows)
        await self._series.touch_materialized(series.id, through=max((r["occurrence_date"] for r in rows), default=None), rescan=rescan)
        await self._db.commit()
        return created

    async def complete_series(self, series_id: uuid.UUID) -> bool:
        series = await self._series.get_series(series_id, for_update=True)
        if series is None or series.status != S.ACTIVE.value:
            await self._db.commit()
            return False
        pattern = pattern_from_row(series)
        last = final_date(pattern)
        if last is None or await self._series.open_count(series.id) > 0:
            await self._db.commit()
            return False
        now = await self._series.db_now()
        earliest = now + self._generation_lead()
        existing = await self._series.existing_dates(series.id, from_date=local_today(now, pattern.time_zone) - timedelta(days=1))
        for d in dates_between(pattern, local_today(now, pattern.time_zone), last, limit=len(existing) + 3):
            if d in existing:
                continue
            if resolve_occurrence(pattern.local_time, pattern.time_zone, d).instant_utc > earliest:
                await self._db.commit()
                return False  # a future slot is still to come
        done = await self._series.cas_series_status(
            series.id, from_statuses=(S.ACTIVE.value,), values=dict(status=S.COMPLETED.value, completed_at=func.now())
        )
        await self._db.commit()
        if done:
            logger.info("gmb_post_series.completed", extra={"series_id": str(series_id)})
        return done

    # ============================================================ worker: generation
    async def run_generation(self, occ_id: uuid.UUID) -> str:
        """Claim (CAS) + generate ONE draft through the existing generation service
        (10B-2 topic, content, 10D image). Never raises."""
        if self._generation is None:  # pragma: no cover - construction error
            raise RuntimeError("generation service is required")
        s = self._settings
        occ = await self._series.get_occurrence(occ_id)
        if occ is None or occ.status != O.PENDING_GENERATION.value:
            return "claim_lost"
        awaiting = await self._series.count_status(occ.series_id, (O.AWAITING_APPROVAL.value, O.GENERATING.value))
        if awaiting >= s.gmb_post_series_max_awaiting_approval:
            return "backpressure"  # the owner has enough drafts to review; do not burn more AI cost
        claimed = await self._series.claim_generation(occ_id, min_lead=self._generation_lead())
        await self._db.commit()
        if claimed is None:
            return "claim_lost"
        return await self._generate_claimed(claimed)

    async def _generate_claimed(self, occ: GmbPostSeriesOccurrence) -> str:
        token = occ.generation_lock_token
        try:
            series = await self._series.get_series(occ.series_id)
            location = await self._locations.get_by_id(occ.gmb_location_id, now=utcnow())
            reason, account = await self._eligibility(location, series)
            if series is None or series.status != S.ACTIVE.value or reason:
                await self._series.cas_occurrence(occ.id, from_statuses=(O.GENERATING.value,), token=token,
                                                  values=dict(status=O.PENDING_GENERATION.value, generation_lock_token=None))
                await self._db.commit()
                return "series_inactive"
            post_id = await self._series.draft_for_occurrence(occ.id)  # crash recovery: reuse, never duplicate
            if post_id is None:
                row = await self._generation.generate(
                    user_id=account.user_id, location_id=occ.gmb_location_id, post_type=GmbPostType.UPDATE,
                    topic=series.topic if series.topic_mode == "MANUAL" else None, details=series.details,
                    cta_text=series.cta_text, offer_details=None, event_details=None,
                    series_occurrence_id=occ.id,
                    # GMB-11C: an AUTO occurrence with no manual/service topic fails
                    # through the existing retry/GENERATION_FAILED path, never a
                    # generic category post.
                    require_topic=True,
                )
                if getattr(row.status, "value", row.status) != "SUCCEEDED":
                    raise RuntimeError("generation did not succeed")
                post_id = row.id
                if series.cta_action_type is not None:
                    # OWNER-INPUT-ONLY structured CTA (GMB-8): the series TEMPLATE is
                    # itself owner-authored, so pre-filling it here is carrying forward
                    # the owner's own input, never an AI decision — set directly on the
                    # attempt (never threaded through `GmbPostGenerationService`, which
                    # must stay CTA-unaware; see that method's own docstring).
                    row.edited_cta_action_type = series.cta_action_type
                    row.edited_cta_url = series.cta_url
                    await self._attempts.save(row)
        except IntegrityError:  # a second SUCCEEDED draft for this occurrence: keep the first
            await self._db.rollback()
            post_id = await self._series.draft_for_occurrence(occ.id)
            if post_id is None:
                return await self._generation_failed(occ, "GENERATION_ERROR")
        except Exception as exc:  # noqa: BLE001 - any generation failure is per-occurrence
            await self._db.rollback()
            # The rollback expired `occ`; reload the committed claim explicitly (a lazy
            # attribute load is not allowed under asyncio). Needed for a failure raised
            # before generation committed anything, e.g. GMB-11C's no-topic refusal.
            await self._db.refresh(occ)
            # GMB-11F: a refusal before any AI call carries a stable reason code.
            block_reason = getattr(getattr(exc, "block_reason", None), "value", None)
            logger.warning("gmb_post_series.generation_failed", extra={
                "occurrence_id": str(occ.id), "error": type(exc).__name__, "block_reason": block_reason,
            })
            return await self._generation_failed(occ, type(exc).__name__, block_reason=block_reason)
        ok = await self._series.cas_occurrence(
            occ.id, from_statuses=(O.GENERATING.value,), token=token, series_active=True,
            values=dict(status=O.AWAITING_APPROVAL.value, post_id=post_id, generation_lock_token=None,
                        next_generation_at=None, failure_reason=None, failure_message=None,
                        generation_block_reason=None),
        )
        await self._db.commit()
        if not ok:  # paused / cancelled / skipped / edited while generating: the draft stays an ordinary draft
            logger.info("gmb_post_series.generated_draft_discarded", extra={"occurrence_id": str(occ.id)})
            return "discarded"
        await self._auto_approve_and_schedule(occ.id)
        return "generated"

    async def _auto_approve_and_schedule(self, occ_id: uuid.UUID) -> str:
        """GMB-12H-2: the consent-gated system approval of a freshly linked draft
        (a no-op for a MANUAL series), then the EXISTING `schedule_occurrence`.
        Never raises: any failure leaves the draft in the owner-approval path, and
        the `schedule_approved` backstop retries an approved-but-unscheduled one."""
        try:
            occ = await self._series.get_occurrence(occ_id)
            if occ is None or occ.status != O.AWAITING_APPROVAL.value:
                return "noop"
            series = await self._series.get_series(occ.series_id)
            if series is None or series.status != S.ACTIVE.value:
                return "noop"
            post_id = occ.post_id
            outcome = await try_auto_approve(
                self._db, self._settings, occurrence=occ, series=series, image_store=self._image_store
            )
            if outcome != AUTO_APPROVED:
                return outcome
            scheduled = await self.schedule_occurrence(occ_id)
            if scheduled == "scheduled":
                logger.info("post_auto_schedule_created", extra={"occurrence_id": str(occ_id), "post_id": str(post_id)})
            return scheduled
        except Exception:  # noqa: BLE001 - the backstop / owner path takes over
            logger.exception("post_auto_approval_schedule_failed", extra={"occurrence_id": str(occ_id)})
            try:
                await self._db.rollback()
            except Exception:  # noqa: BLE001
                pass
            return "error"

    async def _generation_failed(
        self, occ: GmbPostSeriesOccurrence, error_name: str, *, block_reason: str | None = None
    ) -> str:
        s = self._settings
        now = await self._series.db_now()
        delay = timedelta(seconds=s.gmb_post_series_generation_retry_delay_seconds)
        can_retry = (
            block_reason not in _NO_RETRY_BLOCKS
            and occ.generation_attempts < s.gmb_post_series_generation_max_attempts
            and now + delay < occ.scheduled_for - self._generation_lead()
        )
        # GMB-11F: a pre-generation block gets its own reason code and plain-language
        # message (no AI call happened, so "generation failed" would be wrong); every
        # other failure keeps the existing message and clears any earlier block reason.
        message = _BLOCK_MESSAGES.get(block_reason) or f"Draft generation failed ({error_name})"
        if can_retry:
            won = await self._series.cas_occurrence(
                occ.id, from_statuses=(O.GENERATING.value,), token=occ.generation_lock_token,
                values=dict(status=O.PENDING_GENERATION.value, generation_lock_token=None, next_generation_at=now + delay,
                            failure_reason="GENERATION_RETRY", failure_message=message,
                            generation_block_reason=block_reason),
            )
            await self._db.commit()
            return "retry" if won else "claim_lost"
        won = await self._series.cas_occurrence(
            occ.id, from_statuses=(O.GENERATING.value,), token=occ.generation_lock_token,
            values=dict(status=O.GENERATION_FAILED.value, generation_lock_token=None, failure_reason="GENERATION_FAILED",
                        failure_message=message, generation_block_reason=block_reason),
        )
        await self._db.commit()
        if won:
            await self._record_outcome(occ.series_id, failure=True)
        return "generation_failed" if won else "claim_lost"

    async def recover_generation(self, occ_id: uuid.UUID, old_token: uuid.UUID | None) -> str:
        """A GENERATING claim older than the TTL belongs to a dead worker: take it
        over (one winner) and either link the draft it already created or return the
        slot to the queue (bounded by the attempt limit)."""
        occ = await self._series.takeover_stale_generation(
            occ_id, old_token=old_token, ttl=timedelta(seconds=self._settings.gmb_post_series_claim_ttl_seconds)
        )
        await self._db.commit()
        if occ is None:
            return "not_stale"
        post_id = await self._series.draft_for_occurrence(occ.id)
        if post_id is not None:
            ok = await self._series.cas_occurrence(
                occ.id, from_statuses=(O.GENERATING.value,), token=occ.generation_lock_token, series_active=True,
                values=dict(status=O.AWAITING_APPROVAL.value, post_id=post_id, generation_lock_token=None, next_generation_at=None),
            )
            await self._db.commit()
            if ok:
                await self._auto_approve_and_schedule(occ.id)
            return "linked" if ok else "discarded"
        return await self._generation_failed(occ, "StaleClaim")
