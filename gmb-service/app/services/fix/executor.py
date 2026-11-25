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
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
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
from app.services.fix.kinds import FIX_KINDS, FixKind, InputsUnavailable, MalformedRead, Match, Observation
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


class _Requeue(Exception):
    def __init__(self, code: str, delay: timedelta, *, consume_attempt: bool = True) -> None:
        self.code, self.delay, self.consume_attempt = code, delay, consume_attempt


class _Fail(Exception):
    def __init__(self, code: str, *, retryable: bool = False, google_code: str | None = None) -> None:
        self.code, self.retryable, self.google_code = code, retryable, google_code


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
        rows = list(await self._db.scalars(select(GmbAuditFix).where(
            GmbAuditFix.status == APPROVED, GmbAuditFix.next_attempt_at <= now)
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
        return list(await self._db.scalars(select(GmbAuditFix.id).where(
            GmbAuditFix.status.in_((UNKNOWN, ACCEPTED_PENDING_GOOGLE)), GmbAuditFix.next_attempt_at <= now)
            .order_by(GmbAuditFix.next_attempt_at).limit(self._s.gmb_fix_batch_size)))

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
        if isinstance(exc, GoogleOAuthGrantInvalidError):
            return _Fail("google_auth_failed")
        if isinstance(exc, GooglePermissionDeniedError):
            return _Fail("permission_denied")
        if isinstance(exc, GoogleResourceNotFoundError):
            return _Fail("location_unavailable")
        if isinstance(exc, GoogleRateLimitedError):
            wait = max(60.0, exc.retry_after_seconds or 0.0)
            return _Requeue("rate_limited", timedelta(seconds=wait))
        if isinstance(exc, GoogleInvalidRequestError):
            return _Fail("google_rejected", google_code=(exc.google_status or str(exc.status_code))[:48])
        return _Requeue("google_unavailable", timedelta(minutes=2))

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
            else:
                await self._requeue(fix, _Requeue("readback_unchanged", timedelta(minutes=1)), now)
        else:
            fix.failure_code = "google_value_changed"
            await self._finish(fix, to=STALE, code="google_value_changed", now=now)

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
                                        owner_service_repo=self._owner_services)
        except InputsUnavailable:
            raise _Requeue("google_unavailable", timedelta(minutes=2)) from None
        if not valid:
            raise _Fail("validation_failed")

        await self._budget(location.id)
        try:
            await self._call(account, state, lambda t: kind.write(
                self._google, access_token=t, location_resource=bare, fix=fix, validate_only=True))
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
                self._google, access_token=t, location_resource=bare, fix=fix, validate_only=False))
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
        await self._apply_observation(kind, fix, obs, now, after_write=True)

    # ======================================================================== read-only reconciliation
    async def reconcile(self, fix_id: uuid.UUID) -> str:
        """UNKNOWN and ACCEPTED_PENDING_GOOGLE fixes: READ only, never write."""
        now = _now()
        fix = await self._db.scalar(select(GmbAuditFix).where(
            GmbAuditFix.id == fix_id, GmbAuditFix.status.in_((UNKNOWN, ACCEPTED_PENDING_GOOGLE)))
            .with_for_update(skip_locked=True).execution_options(populate_existing=True))
        if fix is None:
            return "skipped"
        try:
            kind = self._kind(fix)
            if not kind.enabled(self._s):
                raise _Requeue("fix_disabled", timedelta(minutes=5), consume_attempt=False)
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

        if fix.status == UNKNOWN:
            await self._apply_observation(kind, fix, obs, now, after_write=True)
        else:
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
        return fix.status
