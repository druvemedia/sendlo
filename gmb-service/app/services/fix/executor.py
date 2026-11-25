"""GMB-AUTOFIX-P2: the fix worker's logic — the ONLY code that writes an approved fix to Google.

Since P3.0 the parts that differ between kinds of fix (flag, update mask, value hash, Google read, comparison,
re-validation, write) live in `app.services.fix.kinds`; only kinds registered in `FIX_KINDS` can execute, and any
other `fix_kind` fails closed (`fix_kind_unsupported`) before a Google call. Today that is DESCRIPTION alone, with
the P2 behaviour described below unchanged.

Per approved fix (claimed with a lease; one EXECUTING fix per location, enforced by a partial unique index):

  1. claim (APPROVED -> EXECUTING, attempt + 1);
  2. re-check everything: the kind is executable, its feature flag, recorded consent for this exact value,
     unexpired content, the kind's code-defined update mask, location still owned by the consenting user, account
     connected and not deleted, owner not restricted, profile verified, the location's Google resource within its
     content window;
  3. read the current value from Google; if it already equals the approved value -> reconcile as applied;
     if it differs from the recorded before-value -> STALE (an intervening edit is never overwritten);
  4. re-validate the approved value against fresh facts;
  5. `validateOnly=true` (a definitive 400/422 -> FAILED, nothing changed);
  6. mark `google_request_started_at` and COMMIT, then the real PATCH;
  7. read back and reconcile: new value -> APPLIED (or ACCEPTED_PENDING_GOOGLE while Google reviews it); the
     original value -> bounded requeue; anything else -> STALE; an ambiguous failure after step 6 -> UNKNOWN,
     resolved later by reading only.

Never re-checked here: the paid plan (owner decision — the recorded approval and consent authorise execution).
Every Google write request (validateOnly and PATCH alike) takes one unit of the per-location edit budget
(<= 6/min; Google allows 10). Retries are bounded (`GMB_FIX_MAX_ATTEMPTS`) and never follow a definitive error.
A change Google reverts is reported (`REVERTED_BY_GOOGLE`) and never re-applied. With `GMB_FIX_ENABLED` off the
worker makes no Google call at all; only the retention sweeps run.

P3.7.1: a fix whose write may have been applied but whose stored record can no longer judge a read-back (a kind's
`unverifiable`, e.g. services Content cleared by the retention sweep while UNKNOWN / ACCEPTED_PENDING_GOOGLE, or a
`FixFail` from its comparison) ends FAILED `outcome_unverifiable_<reason>` without another Google call — never
"not applied", never success, never a resend.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.models.gmb_audit_fix import (
    ACCEPTED_PENDING_GOOGLE,
    ACTOR_SYSTEM,
    ACTOR_WORKER,
    APPLIED,
    APPROVED,
    EXECUTING,
    EXPIRED,
    FAILED,
    GENERATING,
    PROPOSED,
    REVERTED_BY_GOOGLE,
    STALE,
    UNKNOWN,
    GmbAuditFix,
)
from app.repositories.gmb_audit_repository import ActiveAuditExists
from app.services.admin_purge_service import DETACHED_GOOGLE_USER_PREFIX
from app.services.audit.catalog import CATALOG_VERSION, ENGINE_VERSION
from app.models.gmb_audit_fix import FIX_KIND_SERVICE_ITEMS, GmbAuditFixEvent
from app.services.fix.kinds import (
    FixFail,
    FixKind,
    FixRequeue,
    InputsUnavailable,
    MalformedRead,
    Match,
    Observation,
    classify_google_error,
)
from app.services.fix.registry import FIX_KINDS  # DESCRIPTION + SERVICE_ITEMS (P3.6)
from app.services.google_client import (
    GoogleAuthExpiredError,
    GoogleInvalidRequestError,
    GoogleOAuthConfigurationError,
    GoogleOAuthGrantInvalidError,
    GooglePermissionDeniedError,
    GoogleRateLimitedError,
    GoogleResourceNotFoundError,
)
from app.services.location_service import _bare_location_resource
from sendlo_shared.account_restrictions import RestrictionState
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.fix_worker")

LOCATION_CONTENT_EXPIRED = "LOCATION_CONTENT_EXPIRED"
_PENDING_BACKOFF = (timedelta(hours=1), timedelta(hours=6), timedelta(hours=24))

# P3.7.1: a fix whose write may have been applied but which can no longer be checked ends FAILED with this code
# prefix (+ the reason), `failure_retryable` false and `google_request_started_at` kept — never "not applied".
OUTCOME_UNVERIFIABLE_PREFIX = "outcome_unverifiable_"
# P3.7.1: a reconciliation that raised unexpectedly is read again only after an exponential delay (event-counted).
RECONCILE_CRASHED = "reconcile_crashed"
_RECONCILE_CRASH_BASE = timedelta(minutes=5)
_RECONCILE_CRASH_MAX = timedelta(hours=6)


# P3.6: the executor's two outcomes live in `kinds` (same constructors), so a kind can raise them too and every
# existing handler below treats them exactly as before.
_Requeue = FixRequeue
_Fail = FixFail


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _backoff(attempt: int) -> timedelta:
    return timedelta(seconds=60 * (2 ** max(0, attempt - 1)))


class FixExecutor:
    """One instance per DB session (worker pass or one fix)."""

    def __init__(self, *, session, settings, google, oauth, fix_repo, location_repo, account_repo, context_repo,
                 owner_service_repo, audit_repo, redis_client, gate, kinds: dict[str, FixKind] | None = None) -> None:
        self._kinds = FIX_KINDS if kinds is None else kinds
        self._db = session
        self._s = settings
        self._google = google
        self._oauth = oauth
        self._fixes = fix_repo
        self._locations = location_repo
        self._accounts = account_repo
        self._contexts = context_repo
        self._owner_services = owner_service_repo
        self._audits = audit_repo
        self._redis = redis_client
        self._gate = gate

    # ======================================================================== sweeps (no Google calls)
    async def sweep(self, now: datetime | None = None) -> int:
        """Proposal expiry, interrupted generations, dead leases, retention. Runs whatever the feature flag."""
        now = now or _now()
        n = 0
        rows = await self._db.scalars(select(GmbAuditFix).where(
            GmbAuditFix.status == PROPOSED, GmbAuditFix.proposal_expires_at <= now).with_for_update(skip_locked=True))
        for fix in rows:
            fix.completed_at = now
            await self._fixes.transition(fix, to=EXPIRED, actor=ACTOR_SYSTEM, code="proposal_expired", now=now)
            n += 1
        rows = await self._db.scalars(select(GmbAuditFix).where(
            GmbAuditFix.status == APPROVED, GmbAuditFix.content_expires_at <= now).with_for_update(skip_locked=True))
        for fix in rows:
            fix.completed_at, fix.next_attempt_at = now, None
            await self._fixes.transition(fix, to=EXPIRED, actor=ACTOR_SYSTEM, code="content_expired", now=now)
            n += 1
        cutoff = now - timedelta(seconds=self._s.gmb_fix_generation_timeout_seconds)
        rows = await self._db.scalars(select(GmbAuditFix).where(
            GmbAuditFix.status == GENERATING, GmbAuditFix.created_at <= cutoff).with_for_update(skip_locked=True))
        for fix in rows:
            fix.failure_code, fix.completed_at = "generation_interrupted", now
            await self._fixes.transition(fix, to=FAILED, actor=ACTOR_SYSTEM, code="generation_interrupted", now=now)
            n += 1
        lease = now - timedelta(seconds=self._s.gmb_fix_claim_ttl_seconds)
        rows = await self._db.scalars(select(GmbAuditFix).where(
            GmbAuditFix.status == EXECUTING, GmbAuditFix.claimed_at <= lease).with_for_update(skip_locked=True))
        for fix in rows:
            fix.claim_token = None
            if fix.google_request_started_at is not None:
                fix.next_attempt_at = now  # the PATCH may have happened: resolve by reading, never by re-sending
                await self._fixes.transition(fix, to=UNKNOWN, actor=ACTOR_SYSTEM, code="lease_expired", now=now)
            elif fix.attempt_count >= self._s.gmb_fix_max_attempts:
                fix.failure_code, fix.failure_retryable, fix.completed_at = "attempts_exhausted", True, now
                await self._fixes.transition(fix, to=FAILED, actor=ACTOR_SYSTEM, code="lease_expired", now=now)
            else:
                fix.next_attempt_at = now
                await self._fixes.transition(fix, to=APPROVED, actor=ACTOR_SYSTEM, code="lease_expired", now=now)
            n += 1
        await self._db.flush()
        cleared = await self._fixes.clear_expired_content(now=now)
        deleted = await self._fixes.delete_expired_metadata(now=now)
        if cleared or deleted:
            logger.info("gmb_fix.retention", extra={"content_cleared": cleared, "metadata_deleted": deleted})
        return n

    async def enqueue_reaudits(self, now: datetime | None = None) -> int:
        """After APPLIED, queue one ordinary audit so the Action Center can verify the fix (VERIFIED_FIXED)."""
        now = now or _now()
        rows = list(await self._db.scalars(select(GmbAuditFix).where(
            GmbAuditFix.status == APPLIED, GmbAuditFix.reaudit_queued_at.is_(None)).limit(self._s.gmb_fix_batch_size)
            .with_for_update(skip_locked=True)))
        for fix in rows:
            fix.reaudit_queued_at = now
            location = await self._locations.get_by_id(fix.gmb_location_id, now=now)
            account = await self._accounts.get_by_id(location.gmb_account_id) if location else None
            if location is None or account is None or not account.connected or location.google_location_resource is None:
                continue
            try:
                async with self._db.begin_nested():
                    await self._audits.insert(user_id=fix.user_id, location_id=location.id,
                                              engine_version=ENGINE_VERSION, catalog_version=CATALOG_VERSION)
            except ActiveAuditExists:
                pass  # a running audit will see the change
        return len(rows)

    # ======================================================================== claiming
    async def claim_due(self, now: datetime | None = None) -> list[tuple[uuid.UUID, uuid.UUID]]:
        """APPROVED fixes whose time has come -> EXECUTING with a fresh lease. One per location (index)."""
        now = now or _now()
        kinds = self._enabled_kinds()
        if not kinds:
            return []
        rows = list(await self._db.scalars(select(GmbAuditFix).where(
            GmbAuditFix.status == APPROVED, GmbAuditFix.next_attempt_at <= now, GmbAuditFix.fix_kind.in_(kinds))
            .order_by(GmbAuditFix.next_attempt_at).limit(self._s.gmb_fix_batch_size)
            .with_for_update(skip_locked=True)))
        claimed = []
        for fix in rows:
            token = uuid.uuid4()
            try:
                async with self._db.begin_nested():
                    fix.claim_token, fix.claimed_at = token, now
                    fix.attempt_count += 1
                    await self._fixes.transition(fix, to=EXECUTING, actor=ACTOR_WORKER, code="claimed", now=now)
            except IntegrityError:
                continue  # another fix of the same location is executing; try again next pass
            claimed.append((fix.id, token))
        return claimed

    async def due_reconciliations(self, now: datetime | None = None) -> list[uuid.UUID]:
        now = now or _now()
        kinds = self._enabled_kinds()
        if not kinds:
            return []
        return list(await self._db.scalars(select(GmbAuditFix.id).where(
            GmbAuditFix.status.in_((UNKNOWN, ACCEPTED_PENDING_GOOGLE)), GmbAuditFix.next_attempt_at <= now,
            GmbAuditFix.fix_kind.in_(kinds))
            .order_by(GmbAuditFix.next_attempt_at).limit(self._s.gmb_fix_batch_size)))

    # ======================================================================== P3.6: services scheduling
    async def schedule_services(self, now: datetime | None = None) -> int:
        """Makes approved services fixes due (decision A1). Only when the SERVICE_ITEMS kind is enabled (both
        flags); only fixes that are APPROVED, never scheduled, approved by their owner with the services consent,
        carrying an approved value and hash, inside their content window, and with no write ever started.
        Idempotent (a scheduled fix has `next_attempt_at` set and is never selected again) and concurrency-safe
        (rows are locked, others' locks skipped). It sets `next_attempt_at` and records a `services_scheduled`
        event, nothing else: no Google call, no execution (the normal claim does that, later)."""
        kind = self._kinds.get(FIX_KIND_SERVICE_ITEMS)
        if kind is None or not kind.enabled(self._s):
            return 0
        now = now or _now()
        rows = list(await self._db.scalars(select(GmbAuditFix).where(
            GmbAuditFix.fix_kind == FIX_KIND_SERVICE_ITEMS, GmbAuditFix.status == APPROVED,
            GmbAuditFix.next_attempt_at.is_(None), GmbAuditFix.approved_at.is_not(None),
            GmbAuditFix.approved_by == GmbAuditFix.user_id,
            GmbAuditFix.consent_text_version == kind.consent_version,
            GmbAuditFix.approved_value.is_not(None), GmbAuditFix.approved_value_hash.is_not(None),
            GmbAuditFix.content_cleared_at.is_(None), GmbAuditFix.content_expires_at > now,
            GmbAuditFix.google_request_started_at.is_(None))
            .order_by(GmbAuditFix.approved_at).limit(self._s.gmb_fix_batch_size)
            .with_for_update(skip_locked=True)))
        for fix in rows:
            fix.next_attempt_at, fix.attempt_count = now, 0
            self._db.add(GmbAuditFixEvent(fix_id=fix.id, from_status=APPROVED, to_status=APPROVED,
                                          actor=ACTOR_SYSTEM, code="services_scheduled"))
        await self._db.flush()
        if rows:
            logger.info("gmb_fix.services_scheduled", extra={"count": len(rows)})
        return len(rows)

    # ======================================================================== helpers
    async def _load_claimed(self, fix_id: uuid.UUID, token: uuid.UUID) -> GmbAuditFix | None:
        return await self._db.scalar(select(GmbAuditFix).where(
            GmbAuditFix.id == fix_id, GmbAuditFix.claim_token == token, GmbAuditFix.status == EXECUTING)
            .with_for_update().execution_options(populate_existing=True))

    async def _context(self, fix: GmbAuditFix, now: datetime):
        """Ownership, account and location re-checks shared by execution and read-only reconciliation."""
        location = await self._locations.get_by_id(fix.gmb_location_id, now=now)
        if location is None:
            raise _Fail("location_unavailable")
        account = await self._accounts.get_by_id(location.gmb_account_id)
        if account is None or account.user_id != fix.user_id:
            raise _Fail("ownership_changed")
        if (account.google_user_id or "").startswith(DETACHED_GOOGLE_USER_PREFIX):
            raise _Fail("account_deleted")
        if not account.connected or not account.refresh_token:
            raise _Fail("account_disconnected")
        state = await self._gate.state(fix.user_id)
        if state is RestrictionState.RESTRICTED:
            raise _Fail("account_restricted")
        if state is RestrictionState.UNKNOWN:
            raise _Requeue("restriction_unknown", timedelta(minutes=2), consume_attempt=False)
        # Content expiry first: an expired location has ALL its Google Content cleared (including `is_verified`).
        if location.google_location_resource is None or (
                location.google_content_expires_at is not None and location.google_content_expires_at <= now):
            raise _Fail(LOCATION_CONTENT_EXPIRED)
        if location.is_verified is not True:
            raise _Fail("profile_not_verified")
        return location, account

    async def _token(self, account) -> str:
        try:
            return await self._oauth.get_valid_access_token(account)
        except GoogleOAuthGrantInvalidError:
            raise _Fail("google_auth_failed") from None
        except GoogleOAuthConfigurationError:
            # Sendlo-side OAuth client misconfiguration (invalid_client, redirect mismatch, …): nothing was sent to
            # Google, the owner's grant and consent stay valid, and operators fixing the configuration makes the
            # identical request succeed. Retried automatically with backoff, like every other non-grant token
            # failure (the photo publisher's convention); on exhaustion -> FAILED attempts_exhausted, which the
            # owner may retry (audit L2: one classification in both layers, never a permanent failure).
            logger.error("gmb_fix.oauth_configuration_error")
            raise _Requeue("google_oauth_configuration", timedelta(minutes=5)) from None
        except ExternalServiceException:
            raise _Requeue("google_unavailable", timedelta(minutes=2)) from None

    async def _call(self, account, state: dict, fn):
        """Runs one Google call; on a 401, ONE forced refresh and one retry (the 401 means the call did nothing)."""
        try:
            return await fn(state["token"])
        except GoogleAuthExpiredError:
            if state.get("refreshed"):
                raise _Fail("google_auth_failed") from None
            state["refreshed"] = True
            try:
                state["token"] = await self._oauth.force_refresh_access_token(account)
            except GoogleOAuthGrantInvalidError:
                raise _Fail("google_auth_failed") from None
            return await fn(state["token"])

    async def _budget(self, location_id: uuid.UUID) -> None:
        """One unit of the per-location edit budget per Google WRITE request (validateOnly included)."""
        try:
            limited = await self._redis.is_rate_limited(
                f"gmb-fix-edits:{location_id}", limit=self._s.gmb_fix_edits_per_minute_per_location, window_seconds=60)
        except Exception:  # noqa: BLE001 - cannot prove we're under budget -> don't write (fail closed)
            raise _Requeue("edit_budget", timedelta(minutes=1), consume_attempt=False) from None
        if limited:
            raise _Requeue("edit_budget", timedelta(minutes=1), consume_attempt=False)

    def _classify(self, exc: Exception) -> Exception:
        """Maps a Google error on a READ or a validateOnly call (nothing changed on Google)."""
        return classify_google_error(exc)

    def _enabled_kinds(self) -> list[str]:
        """The fix kinds whose own flags are on (P3.6: SERVICE_ITEMS needs GMB_FIX_ENABLED and
        GMB_SERVICES_FIX_ENABLED). Only these are claimed or reconciled, so a disabled kind never takes batch slots."""
        return [name for name, kind in self._kinds.items() if kind.enabled(self._s)]

    def _kind(self, fix: GmbAuditFix) -> FixKind:
        kind = self._kinds.get(fix.fix_kind)
        if kind is None:
            raise _Fail("fix_kind_unsupported")  # never executed: no handler, no Google call
        return kind

    async def _observe(self, kind: FixKind, account, state: dict, bare: str):
        raw = await self._call(account, state, lambda t: kind.read(self._google, access_token=t,
                                                                   location_resource=bare))
        try:
            return kind.observe(raw), raw
        except MalformedRead:
            # A malformed answer is never interpreted (an absent value would otherwise read as "changed" or
            # "applied"): retry later, write nothing.
            raise _Requeue("google_unavailable", timedelta(minutes=2)) from None

    # ======================================================================== outcomes
    async def _finish(self, fix: GmbAuditFix, *, to: str, code: str, now: datetime) -> None:
        fix.claim_token = None
        if to == APPLIED:
            fix.applied_at = fix.applied_at or now
            fix.content_expires_at = min(fix.content_expires_at,
                                         fix.applied_at + timedelta(days=self._s.gmb_fix_content_retention_days))
        if to in (APPLIED, FAILED, STALE, EXPIRED, REVERTED_BY_GOOGLE):
            fix.next_attempt_at = None
        if to in (APPLIED, FAILED, EXPIRED, REVERTED_BY_GOOGLE):
            fix.completed_at = now
        fix.readback_checked_at = now if to in (APPLIED, ACCEPTED_PENDING_GOOGLE, STALE, REVERTED_BY_GOOGLE) \
            else fix.readback_checked_at
        await self._fixes.transition(fix, to=to, actor=ACTOR_WORKER, code=code, now=now)

    async def _requeue(self, fix: GmbAuditFix, r: _Requeue, now: datetime) -> None:
        if not r.consume_attempt and fix.status == EXECUTING:
            fix.attempt_count = max(0, fix.attempt_count - 1)
        if r.consume_attempt and fix.attempt_count >= self._s.gmb_fix_max_attempts:
            fix.failure_code, fix.failure_retryable = "attempts_exhausted", True
            await self._finish(fix, to=FAILED, code=r.code, now=now)
            return
        fix.claim_token, fix.google_request_started_at = None, None
        fix.next_attempt_at = now + (r.delay if not r.consume_attempt else max(r.delay, _backoff(fix.attempt_count)))
        await self._fixes.transition(fix, to=APPROVED, actor=ACTOR_WORKER, code=r.code, now=now)

    async def _apply_observation(self, kind: FixKind, fix: GmbAuditFix, obs: Observation, now: datetime, *,
                                 after_write: bool) -> None:
        match = kind.match(fix, obs)
        if match is Match.APPROVED:
            if obs.pending:
                fix.pending_recheck_until = fix.pending_recheck_until or now + timedelta(days=self._s.gmb_fix_pending_recheck_days)
                fix.next_attempt_at = now + _PENDING_BACKOFF[0]
                await self._finish(fix, to=ACCEPTED_PENDING_GOOGLE, code="pending_google_review", now=now)
            else:
                await self._finish(fix, to=APPLIED, code="readback_matches", now=now)
        elif match is Match.BEFORE:
            if obs.pending and after_write:
                fix.pending_recheck_until = fix.pending_recheck_until or now + timedelta(days=self._s.gmb_fix_pending_recheck_days)
                fix.next_attempt_at = now + _PENDING_BACKOFF[0]
                await self._finish(fix, to=ACCEPTED_PENDING_GOOGLE, code="pending_google_review", now=now)
            elif after_write and not getattr(kind, "rewrite_if_unchanged", True):
                await self._unchanged_after_write(kind, fix, now)  # decision B: read again later, never resend
            else:
                await self._requeue(fix, _Requeue("readback_unchanged", timedelta(minutes=1)), now)
        elif after_write and getattr(kind, "mismatch_fails", False):
            # Decision C: after our write Google shows neither the original nor exactly the approved result.
            fix.failure_code, fix.google_result_code = "readback_mismatch", "readback_mismatch"
            logger.error("gmb_fix.readback_mismatch", extra={"fix_id": str(fix.id), "fix_kind": fix.fix_kind})
            await self._finish(fix, to=FAILED, code="readback_mismatch", now=now)
        else:
            fix.failure_code = "google_value_changed"
            await self._finish(fix, to=STALE, code="google_value_changed", now=now)

    async def _unchanged_after_write(self, kind: FixKind, fix: GmbAuditFix, now: datetime) -> None:
        """After a potentially-applied write Google still shows the original value: stay UNKNOWN and read again
        (backing off) until `unchanged_window` after the write started; then fail `write_not_applied`. Never a
        second write."""
        started = fix.google_request_started_at or now
        if now >= started + getattr(kind, "unchanged_window", timedelta(hours=24)):
            fix.failure_code = "write_not_applied"
            logger.warning("gmb_fix.write_not_applied", extra={"fix_id": str(fix.id), "fix_kind": fix.fix_kind})
            await self._finish(fix, to=FAILED, code="write_not_applied", now=now)
            return
        since = now - started
        step = _PENDING_BACKOFF[0] if since < timedelta(hours=6) else _PENDING_BACKOFF[1]
        fix.next_attempt_at = now + step
        fix.claim_token = None
        if fix.status != UNKNOWN:
            await self._fixes.transition(fix, to=UNKNOWN, actor=ACTOR_WORKER, code="readback_unchanged", now=now)
        else:
            fix.readback_checked_at = now
            await self._db.flush()

    async def _finish_unverifiable(self, fix: GmbAuditFix, reason: str, now: datetime) -> None:
        """P3.7.1: a write that may have been applied can no longer be checked (e.g. its Content was cleared by the
        retention sweep while it was UNKNOWN / ACCEPTED_PENDING_GOOGLE). Terminal FAILED with an explicit code that
        says the OUTCOME is unknown — never "not applied" (no `write_not_applied`, no EXPIRED) and never success.
        `google_request_started_at` is kept (the API keeps showing `sent_to_google`), `failure_retryable` is false
        (nothing may be re-sent), and the event log keeps the UNKNOWN / ACCEPTED_PENDING_GOOGLE history."""
        code = (OUTCOME_UNVERIFIABLE_PREFIX + reason)[:48]
        fix.failure_code, fix.failure_retryable = code, False
        logger.warning("gmb_fix.outcome_unverifiable", extra={
            "fix_id": str(fix.id), "fix_kind": fix.fix_kind, "from_status": fix.status, "reason": reason})
        await self._finish(fix, to=FAILED, code=code, now=now)

    async def _judge_after_write(self, kind: FixKind, fix: GmbAuditFix, obs: Observation, now: datetime) -> None:
        """A read-back after a potentially-applied write. A `FixFail` from the kind's comparison means the stored
        record can't judge it: the outcome is unverifiable, never "not applied" (P3.7.1)."""
        try:
            if fix.status == ACCEPTED_PENDING_GOOGLE:
                await self._recheck_pending(kind, fix, obs, now)
            else:
                await self._apply_observation(kind, fix, obs, now, after_write=True)
        except _Fail as failed:
            await self._finish_unverifiable(fix, failed.code, now)

    async def defer_crashed_reconciliation(self, fix_id: uuid.UUID, now: datetime | None = None) -> timedelta | None:
        """P3.7.1: `reconcile` raised unexpectedly and its transaction rolled back, leaving the fix due. Push its next
        read back (5 min, doubling per earlier crash of this fix, at most 6 h) and record a `reconcile_crashed`
        event, so a repeatedly failing fix can neither keep the worker from sleeping nor hold the head of the
        reconciliation queue. Status, Content and `google_request_started_at` are untouched; nothing is read from or
        written to Google. None if the fix is gone, locked elsewhere or no longer being reconciled."""
        now = now or _now()
        fix = await self._db.scalar(select(GmbAuditFix).where(
            GmbAuditFix.id == fix_id, GmbAuditFix.status.in_((UNKNOWN, ACCEPTED_PENDING_GOOGLE)))
            .with_for_update(skip_locked=True).execution_options(populate_existing=True))
        if fix is None:
            return None
        crashes = int(await self._db.scalar(select(func.count()).select_from(GmbAuditFixEvent).where(
            GmbAuditFixEvent.fix_id == fix.id, GmbAuditFixEvent.code == RECONCILE_CRASHED)) or 0)
        delay = min(_RECONCILE_CRASH_BASE * (2 ** min(crashes, 16)), _RECONCILE_CRASH_MAX)
        fix.next_attempt_at = now + delay
        self._db.add(GmbAuditFixEvent(fix_id=fix.id, from_status=fix.status, to_status=fix.status,
                                      actor=ACTOR_SYSTEM, code=RECONCILE_CRASHED))
        await self._db.flush()
        return delay

    # ======================================================================== execution
    async def execute(self, fix_id: uuid.UUID, token: uuid.UUID) -> str:
        fix = await self._load_claimed(fix_id, token)
        if fix is None:
            return "lost_claim"
        now = _now()
        try:
            await self._execute(fix, now)
        except _Requeue as r:
            await self._requeue(fix, r, now)
        except _Fail as f:
            fix.failure_code, fix.failure_retryable = f.code, f.retryable
            fix.google_result_code = f.google_code or fix.google_result_code
            if f.code == "content_expired":
                await self._finish(fix, to=EXPIRED, code=f.code, now=now)
            else:
                await self._finish(fix, to=FAILED, code=f.code, now=now)
        logger.info("gmb_fix.executed", extra={"fix_id": str(fix.id), "status": fix.status, "code": fix.failure_code})
        return fix.status

    async def _execute(self, fix: GmbAuditFix, now: datetime) -> None:
        kind = self._kind(fix)
        if not kind.enabled(self._s):
            raise _Requeue("fix_disabled", timedelta(minutes=5), consume_attempt=False)
        if (fix.approved_at is None or fix.consent_text_version is None or fix.approved_by != fix.user_id
                or not fix.approved_value or fix.approved_value_hash != kind.value_hash(fix.approved_value)):
            raise _Fail("consent_invalid")
        required_consent = getattr(kind, "consent_version", None)
        if required_consent is not None and fix.consent_text_version != required_consent:
            raise _Fail("consent_invalid")  # e.g. a P2 description consent never authorises a services write
        if not getattr(kind, "rewrite_if_unchanged", True) and fix.google_request_started_at is not None:
            # Decision B: a write that may have been applied already started for this approval: only ever read.
            fix.next_attempt_at, fix.claim_token = now, None
            await self._fixes.transition(fix, to=UNKNOWN, actor=ACTOR_WORKER, code="write_already_started", now=now)
            return
        if fix.content_cleared_at is not None or fix.content_expires_at <= now:
            raise _Fail("content_expired")
        if fix.update_mask != kind.update_mask:
            raise _Fail("mask_invalid")
        location, account = await self._context(fix, now)
        bare = _bare_location_resource(location.google_location_resource)
        state = {"token": await self._token(account)}

        try:
            obs, raw = await self._observe(kind, account, state, bare)
        except (_Fail, _Requeue):
            raise
        except Exception as exc:  # noqa: BLE001
            raise self._classify(exc) from None
        match = kind.match(fix, obs)
        if match is Match.APPROVED:
            await self._apply_observation(kind, fix, obs, now, after_write=False)  # already live (e.g. an earlier run)
            return
        if match is not Match.BEFORE:
            # Someone (the owner on Google, or Google itself) changed the value since the proposal: never
            # overwrite it. The owner must review a new proposal.
            fix.failure_code = "google_value_changed"
            await self._finish(fix, to=STALE, code="google_value_changed", now=now)
            return
        try:
            valid = await kind.validate(fix, raw, location=location, context_repo=self._contexts,
                                        owner_service_repo=self._owner_services, redis=self._redis,
                                        read=lambda fn: self._call(account, state, fn), google=self._google,
                                        location_resource=bare)
        except InputsUnavailable:
            raise _Requeue("google_unavailable", timedelta(minutes=2)) from None
        if not valid:
            raise _Fail("validation_failed")
        prepared = None if valid is True else valid

        await self._budget(location.id)
        try:
            await self._call(account, state, lambda t: kind.write(
                self._google, access_token=t, location_resource=bare, fix=fix, validate_only=True, prepared=prepared))
        except (_Fail, _Requeue):
            raise
        except Exception as exc:  # noqa: BLE001
            raise self._classify(exc) from None

        await self._budget(location.id)
        fix.google_request_started_at = _now()
        await self._db.commit()  # durable BEFORE the write: a crash from here on is resolved by reading
        await self._db.refresh(fix, with_for_update=True)
        try:
            await self._call(account, state, lambda t: kind.write(
                self._google, access_token=t, location_resource=bare, fix=fix, validate_only=False, prepared=prepared))
        except _Fail:
            raise
        except GoogleRateLimitedError as exc:  # a 429 changed nothing
            fix.google_request_started_at = None
            raise self._classify(exc) from None
        except (GoogleInvalidRequestError, GooglePermissionDeniedError, GoogleResourceNotFoundError,
                GoogleOAuthGrantInvalidError) as exc:
            raise self._classify(exc) from None  # definitive: nothing applied
        except Exception:  # noqa: BLE001 - 5xx / timeout / transport: Google MAY have applied it
            fix.next_attempt_at = now + timedelta(minutes=1)
            await self._finish(fix, to=UNKNOWN, code="ambiguous_write", now=now)
            return
        try:
            obs, _ = await self._observe(kind, account, state, bare)
        except Exception:  # noqa: BLE001 - the write happened; we just can't see it yet
            fix.next_attempt_at = now + timedelta(minutes=1)
            await self._finish(fix, to=UNKNOWN, code="readback_failed", now=now)
            return
        await self._judge_after_write(kind, fix, obs, now)  # never lets a FixFail turn into EXPIRED / "not applied"

    # ======================================================================== read-only reconciliation
    async def reconcile(self, fix_id: uuid.UUID) -> str:
        """UNKNOWN and ACCEPTED_PENDING_GOOGLE fixes: READ only, never write."""
        now = _now()
        fix = await self._db.scalar(select(GmbAuditFix).where(
            GmbAuditFix.id == fix_id, GmbAuditFix.status.in_((UNKNOWN, ACCEPTED_PENDING_GOOGLE)))
            .with_for_update(skip_locked=True).execution_options(populate_existing=True))
        if fix is None:
            return "skipped"
        unverifiable: str | None = None
        try:
            kind = self._kind(fix)
            if not kind.enabled(self._s):
                raise _Requeue("fix_disabled", timedelta(minutes=5), consume_attempt=False)
            # P3.7.1: a record that can no longer judge a read-back is resolved without reading Google at all.
            check = getattr(kind, "unverifiable", None)
            unverifiable = check(fix) if check is not None else None
            if unverifiable is None:
                location, account = await self._context(fix, now)
                state = {"token": await self._token(account)}
                try:
                    obs, _ = await self._observe(kind, account, state,
                                                 _bare_location_resource(location.google_location_resource))
                except (_Fail, _Requeue):
                    raise
                except Exception as exc:  # noqa: BLE001
                    raise self._classify(exc) from None
        except _Requeue as r:
            fix.next_attempt_at = now + r.delay
            await self._db.flush()
            return fix.status
        except _Fail as f:
            fix.failure_code = f.code
            await self._finish(fix, to=FAILED, code=f.code, now=now)
            return fix.status

        if unverifiable is not None:
            await self._finish_unverifiable(fix, unverifiable, now)
        else:
            await self._judge_after_write(kind, fix, obs, now)
        return fix.status

    async def _recheck_pending(self, kind: FixKind, fix: GmbAuditFix, obs: Observation, now: datetime) -> None:
        """ACCEPTED_PENDING_GOOGLE: Google accepted the write and was reviewing it at the last read."""
        if kind.match(fix, obs) is Match.APPROVED and not obs.pending:
            await self._finish(fix, to=APPLIED, code="google_review_done", now=now)
        elif obs.pending and (fix.pending_recheck_until is None or now < fix.pending_recheck_until):
            # Still under Google's review: back off 1 h -> 6 h -> daily, measured from when the write started.
            since = now - (fix.google_request_started_at or fix.updated_at or now)
            step = (_PENDING_BACKOFF[0] if since < timedelta(hours=6)
                    else _PENDING_BACKOFF[1] if since < timedelta(hours=48) else _PENDING_BACKOFF[2])
            fix.next_attempt_at = now + step
            fix.readback_checked_at = now
            await self._db.flush()
        elif obs.pending:
            fix.failure_code = "pending_review_timeout"
            await self._finish(fix, to=FAILED, code="pending_review_timeout", now=now)
        else:
            fix.failure_code = "google_reverted"
            await self._finish(fix, to=REVERTED_BY_GOOGLE, code="google_reverted", now=now)
