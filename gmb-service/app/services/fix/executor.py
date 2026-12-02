"""GMB-AUTOFIX-P2: the fix worker's logic — the ONLY code that writes an approved fix to Google.

Since P3.0 the parts that differ between kinds of fix (flag, update mask, value hash, Google read, comparison,
re-validation, write) live in `app.services.fix.kinds`; only kinds registered in `FIX_KINDS` can execute, and any
other `fix_kind` fails closed (`fix_kind_unsupported`) before a Google call. Two kinds are registered
(`app.services.fix.registry`): DESCRIPTION (P2, `profile.description`) and SERVICE_ITEMS (P3.6, `serviceItems`, which
additionally needs `GMB_SERVICES_FIX_ENABLED`). Both follow the steps below; their per-kind differences are the
`FixKind` attributes.

Per approved fix (claimed with a lease; one EXECUTING fix per location, enforced by a partial unique index, and
since P3.7.2 the per-location guard in `claim_due`):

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
     original value -> UNKNOWN, read again (never re-sent) until the new value appears or, 24 h after the write
     started, FAILED `write_not_applied` (P3.7.4: both kinds; P2 used to requeue and re-send here); anything else ->
     STALE (descriptions) or FAILED `readback_mismatch` (services); an ambiguous failure after step 6 -> UNKNOWN,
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

P3.7.2 (per-location concurrency): beyond the one-EXECUTING-per-location index, a fix whose write is unresolved
(UNKNOWN / ACCEPTED_PENDING_GOOGLE) blocks claims of other fixes writing the same field of that location (both
kinds replace the whole field, so a second write would replace the first); other fields proceed once nothing is
EXECUTING. A fix whose approved base another potentially-applied fix already replaced goes STALE
`base_superseded` without a Google call. Both are decided atomically under the location row lock in `claim_due`.
After the pre-write commit, the worker re-checks under the row lock that it still owns the execution and otherwise
writes nothing (`gmb_fix.claim_lost_before_write`).

M2.4 (cross-account coordination): one Google profile can be reached through several `gmb_locations` rows (two
Sendlo accounts, or a deleted account and a reconnect), so every rule above is applied per Google PROFILE, not per
row:
  * MATCHING — another fix concerns the candidate's profile when it is on the same location row (legacy rule, the
    only one for a fix whose `resource_key` is NULL) OR its stored `resource_key` equals the candidate's live
    resource under that fix's own secret version (`ResourceKeyring.candidate_keys`: every accepted version, never
    just the current one). Only stored keys, statuses, hashes and timestamps are compared — no proposal content
    and no other row's Google resource is read.
  * LOCKING — besides the location row lock, a claim takes the transaction-scoped advisory try-lock
    `pg_try_advisory_xact_lock(hashtextextended('gmb-fix-resource:' || <live canonical resource>, 0))`, never waited
    on: identical on every instance and under every secret version. It is held from the blocker and supersession
    decisions until the claim transaction commits; from then on the EXECUTING row (matched by key or row, and the
    `uq_gmb_audit_fixes_executing_resource` backstop) excludes other claims of the profile.
  * FAIL CLOSED — without a valid keyring, or with any stored key version not loaded, NOTHING is claimed (read-only
    reconciliation continues). A candidate whose location has no live, valid identity, or whose stored key no
    longer matches it, ends FAILED (`LOCATION_CONTENT_EXPIRED` / `location_identity_invalid` / `resource_changed`)
    with no Google call.
  * W5 (a write that may be on Google and can no longer be reconciled: `outcome_unverifiable_*`,
    `pending_review_timeout`, a FAILED or CANCELLED fix that left UNKNOWN / ACCEPTED_PENDING_GOOGLE, e.g. on
    account deletion) blocks the same field until its gate opens — unknown-origin: write marker + 24 h;
    pending-origin: `pending_recheck_until` (no deadline recorded: no gate, it keeps blocking). An open gate never
    releases anything by itself: it stays "may be applied" (supersession), and a candidate is then only written
    after its OWN fresh read shows its base value, the profile's identity and `hasPendingEdits` false (the checked
    claim, `_check_unresolved_writes`); pending edits requeue it without using an attempt and, past the W5 fix's
    escalation horizon, record `manual_resolution_required`.
  * M2.5 MANUAL RESOLUTION (`app.services.fix.resolution`; two administrators, write-once history — see the
    migration for exactly what the database enforces and against whom): a resolved fix is no longer W5 — it neither
    blocks nor needs the W5 checked claim. `not_applied` also stops it counting as "may be applied" (it never
    supersedes), but (M3, owner decision) keeps a POST-RESOLUTION GATE: a same-field write of the profile first needs
    a fresh read showing `hasPendingEdits` EXPLICITLY false (absent = unconfirmed, requeued) on EVERY attempt until
    one actually commits its write-start marker; only that commit records the gate cleared (`pending_gate_cleared`,
    atomically with the marker — N1; `related_fix_id` = the waiting fix), and only then is the gate gone — unless
    that write proves not to be on Google: Google DEFINITIVELY refuses it (429, definitive 4xx, a second received
    401 after the refresh — R1) or reconciliation proves it not applied (`write_not_applied`, M3 follow-up). Then
    exactly that fix's clearings are reopened (`pending_gate_reopened`, same attribution) with its requeue or
    failure, and the next write needs an explicit false again. Never while UNKNOWN or on an ambiguous outcome.
    `applied` keeps "may be applied", and
    also supersedes a waiting fix whose base was seen before the operator observed the applied value
    (`manual_observed_at`). A waiting fix is never claimed or executed by the resolution: the worker claims it later,
    and it makes its own fresh read and base check. The retention sweep never deletes an unresolved W5 fix or a fix
    with resolution history (and the database refuses it too).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased

from app.models.gmb_audit_fix import (
    ACCEPTED_PENDING_GOOGLE,
    ACTOR_SYSTEM,
    ACTOR_WORKER,
    APPLIED,
    APPROVED,
    CANCELLED,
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
from app.models.gmb_location import GmbLocation
from app.services.fix.registry import FIX_KINDS  # DESCRIPTION + SERVICE_ITEMS (P3.6)
from app.services.fix.resource_key import (
    InvalidLocationResource,
    ResourceKeyConfigError,
    ResourceKeyring,
    canonical_location_resource,
    stored_resource_key,
    version_label,
    version_number,
)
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

# P3.7.2: per-location write guard. A fix whose write may still be in flight on Google (Google may yet apply it, or
# is reviewing it) blocks every other fix that writes the SAME field (update mask) of that location; any EXECUTING
# fix blocks every other write of that location (as the partial unique index always has).
_WRITE_UNRESOLVED = (UNKNOWN, ACCEPTED_PENDING_GOOGLE)
#: STALE code (event and `failure_code`) of a fix whose approved base another potentially-applied fix replaced.
BASE_SUPERSEDED = "base_superseded"
# FAILED codes that say the write is not on Google: `write_not_applied` (24 h of read-backs still showing the
# original value); `attempts_exhausted` (since P3.7.4 no kind requeues after a sent write, so attempts run out only on
# pre-write retries or 429s, which change nothing — and a 429 clears the write marker anyway).
_FAILED_NOT_APPLIED = ("write_not_applied", "attempts_exhausted")
# FAILED codes that mean "Google may have applied the write" wherever they were reached.
_FAILED_MAYBE_APPLIED = ("readback_mismatch", "pending_review_timeout")

# M2.4: W5 — a write that may be on Google and can no longer be reconciled (see the module docstring).
#: Unknown-origin W5 (never seen under Google review): same-field blocker until write marker + this.
UNKNOWN_ORIGIN_GATE = timedelta(hours=24)
#: Unknown-origin W5: a checked claim still finding pending edits after write marker + this escalates to manual
#: resolution (pending-origin: at `pending_recheck_until`, which is also its gate).
UNKNOWN_ORIGIN_ESCALATION = timedelta(days=30)
#: Checked claim: pending edits on the profile -> requeue (no attempt used) for this long; an ambiguous read -> this.
CHECKED_CLAIM_PENDING_DELAY = timedelta(hours=6)
CHECKED_CLAIM_AMBIGUOUS_DELAY = timedelta(minutes=30)
#: Event code (on the W5 fix, recorded once) and log line: an operator must resolve that write (M2.5 route).
MANUAL_RESOLUTION_REQUIRED = "manual_resolution_required"
#: FAILED codes of a candidate refused at claim for its identity (no Google call).
RESOURCE_CHANGED = "resource_changed"
LOCATION_IDENTITY_INVALID = "location_identity_invalid"
#: FAILED codes that never make a fix W5 even when reached from UNKNOWN / ACCEPTED_PENDING_GOOGLE: the write is
#: judged absent (`write_not_applied`, `attempts_exhausted`) or Google showed a different value (`readback_mismatch`,
#: W4 — it stays "may be applied" for supersession, and the next fix's own read sees that value).
_FAILED_NOT_W5 = (*_FAILED_NOT_APPLIED, "readback_mismatch")
#: Statuses a write's outcome is unresolved in; a terminal fix that LEFT one of them without a read proving the
#: outcome is W5 (EXECUTING included for a cancellation; account deletion only cancels UNKNOWN today).
_LEFT_UNRESOLVED_FROM = (EXECUTING, UNKNOWN, ACCEPTED_PENDING_GOOGLE)
#: M2.5 manual-resolution outcomes (`gmb_audit_fixes.manual_resolution`).
MANUAL_APPLIED, MANUAL_NOT_APPLIED = "applied", "not_applied"
#: M2.5 / M3 (owner decision): after a `not_applied` resolution the pending-edits safety check stays until a fresh
#: read shows `hasPendingEdits` EXPLICITLY false. N1: this event on the resolved fix records that confirmation, only
#: in the commit that starts the write it allowed, timestamped at the read; `related_fix_id` names that waiting fix.
#: A read that omits the flag is "unconfirmed": requeue, never written.
PENDING_GATE_CLEARED = "pending_gate_cleared"
#: Appended (never an update or delete — the events of a resolved fix are append-only), with the same
#: `related_fix_id`, when the write that cleared a gate turns out NOT to be on Google: R1 — Google DEFINITIVELY
#: refused it after its write-start commit (429, definitive 4xx, an auth or preparation failure of the write call,
#: a second received 401 after the refresh); M3 follow-up — reconciliation proved it not applied
#: (`write_not_applied`). The gate is open again: the next write of that profile and field must read Google and see
#: an explicit false again. The gate is cleared while clearings outnumber reopenings.
PENDING_GATE_REOPENED = "pending_gate_reopened"
POST_RESOLUTION_UNCONFIRMED_DELAY = timedelta(minutes=30)


def _same_profile(other, *, location_id, key_pairs=(), same_key_as=None):
    """`other` concerns the candidate's Google profile: the same location row (the legacy rule — the only one for a
    fix with no stored key), or a stored key equal to the candidate's live key under `other`'s own version
    (`key_pairs`: (version number, digest) for every accepted version). `same_key_as` (an outer fix, for the
    pre-filter without the live resource) matches on an identical stored key and version instead."""
    conditions = [other.gmb_location_id == location_id]
    conditions += [and_(other.resource_key_version == number, other.resource_key == digest)
                   for number, digest in key_pairs]
    if same_key_as is not None:
        conditions.append(and_(same_key_as.resource_key.is_not(None), other.resource_key == same_key_as.resource_key,
                               other.resource_key_version == same_key_as.resource_key_version))
    return or_(*conditions)


def _left_unresolved(other, to_status, from_statuses=_LEFT_UNRESOLVED_FROM):
    """`other` reached `to_status` straight from a state whose write outcome was unresolved (event log)."""
    event = aliased(GmbAuditFixEvent)
    return exists().where(event.fix_id == other.id, event.to_status == to_status,
                          event.from_status.in_(from_statuses))


def _unreadable_unresolved(other):
    """W5: `other`'s write started and may be on Google, nothing can reconcile it any more, and no two-person manual
    resolution (M2.5, write-once and database-enforced) has settled it."""
    return and_(other.google_request_started_at.is_not(None), other.manual_resolution.is_(None), or_(
        and_(other.status == FAILED, or_(
            other.failure_code.startswith(OUTCOME_UNVERIFIABLE_PREFIX, autoescape=True),
            other.failure_code == "pending_review_timeout",
            # F4 type (e.g. `account_deleted` during reconciliation). FAILED straight from EXECUTING is the
            # executor's own verdict on its write (a definitive rejection is W2) or a read-back code above.
            and_(or_(other.failure_code.is_(None), other.failure_code.not_in(_FAILED_NOT_W5)),
                 _left_unresolved(other, FAILED, _WRITE_UNRESOLVED)))),
        and_(other.status == CANCELLED, _left_unresolved(other, CANCELLED))))


def _pending_origin(other):
    """`other` was ever observed under Google review (ACCEPTED_PENDING_GOOGLE), by its deadline or its event log."""
    event = aliased(GmbAuditFixEvent)
    return or_(other.pending_recheck_until.is_not(None), exists().where(
        event.fix_id == other.id,
        or_(event.to_status == ACCEPTED_PENDING_GOOGLE, event.from_status == ACCEPTED_PENDING_GOOGLE)))


def _w5_gate_open(other, now):
    """A W5 fix's gate: unknown-origin at write marker + 24 h; pending-origin at its recorded
    `pending_recheck_until` — none recorded, no gate (never invented). Opening it releases nothing by itself."""
    return or_(and_(~_pending_origin(other), other.google_request_started_at + UNKNOWN_ORIGIN_GATE <= now),
               and_(other.pending_recheck_until.is_not(None), other.pending_recheck_until <= now))


def _pending_gate_cleared(other):
    """M3: a write-start after a fresh read showing `hasPendingEdits` explicitly false cleared `other`'s post-resolution
    gate, and that write has not since been shown absent from Google (R1 refusal, `write_not_applied`): more clearing
    events than reopening events. Every reopening pairs with an outstanding clearing of the SAME waiting fix
    (`related_fix_id`, `_reopen_gates`), and writes of one profile and field are serialised by the claim, so the
    counts decide; both events are append-only."""
    cleared, reopened = aliased(GmbAuditFixEvent), aliased(GmbAuditFixEvent)
    count_cleared = select(func.count()).where(cleared.fix_id == other.id,
                                               cleared.code == PENDING_GATE_CLEARED).scalar_subquery()
    count_reopened = select(func.count()).where(reopened.fix_id == other.id,
                                                reopened.code == PENDING_GATE_REOPENED).scalar_subquery()
    return count_cleared > count_reopened


def _post_resolution_gate(other):
    """M3: `other` was resolved `not_applied` by two administrators and no fresh read has yet confirmed that Google
    shows no pending edits — a same-field write of its profile must first see `hasPendingEdits` explicitly false."""
    return and_(other.manual_resolution == MANUAL_NOT_APPLIED, ~_pending_gate_cleared(other))


async def stored_key_versions(session) -> list[tuple[int, int]]:
    """(version number, fixes) for EVERY stored resource-key version on any retained fix row — the exact set claims
    require (`FixExecutor._claim_keyring`): no version listed here may be retired while a row still carries it."""
    rows = await session.execute(select(GmbAuditFix.resource_key_version, func.count()).where(
        GmbAuditFix.resource_key_version.is_not(None)).group_by(GmbAuditFix.resource_key_version)
        .order_by(GmbAuditFix.resource_key_version))
    return [(int(version), int(count)) for version, count in rows.all()]


def _write_blocked(other, *, same_profile, update_mask, fix_id, now):
    """`other` (an aliased fix of the candidate's profile, `same_profile`) stops the candidate from being claimed
    now: EXECUTING (any field); or, on the same field, UNKNOWN / ACCEPTED_PENDING_GOOGLE or W5 before its gate."""
    return and_(same_profile, other.id != fix_id, or_(
        other.status == EXECUTING,
        and_(other.update_mask == update_mask, or_(
            other.status.in_(_WRITE_UNRESOLVED),
            and_(_unreadable_unresolved(other), ~_w5_gate_open(other, now))))))


def _maybe_applied(other):
    """`other`'s write may be on Google: its write started, and its outcome is unresolved, applied, or a failure
    that does not prove the write absent. A FAILED fix counts when its code says so, or when it failed while its
    write was unresolved (e.g. its account was disconnected during reconciliation); never `write_not_applied` /
    `attempts_exhausted`, and never a definitive rejection of the write itself (FAILED straight from EXECUTING).
    M2.4: also a CANCELLED fix that left an unresolved state (account deletion of an UNKNOWN fix) — W5 counts as
    "may be applied" whatever its gate. M2.5: never once two administrators resolved it `not_applied`."""
    event = aliased(GmbAuditFixEvent)
    failed_while_unresolved = exists().where(event.fix_id == other.id, event.to_status == FAILED,
                                             event.from_status.in_(_WRITE_UNRESOLVED))
    return and_(other.google_request_started_at.is_not(None),
                or_(other.manual_resolution.is_(None), other.manual_resolution != MANUAL_NOT_APPLIED), or_(
        other.status.in_((EXECUTING, UNKNOWN, ACCEPTED_PENDING_GOOGLE, APPLIED)),
        and_(other.status == FAILED,
             or_(other.failure_code.is_(None), other.failure_code.not_in(_FAILED_NOT_APPLIED)),
             or_(other.failure_code.in_(_FAILED_MAYBE_APPLIED),
                 other.failure_code.startswith(OUTCOME_UNVERIFIABLE_PREFIX, autoescape=True),
                 failed_while_unresolved)),
        and_(other.status == CANCELLED, _left_unresolved(other, CANCELLED))))


def _supersedes(other, *, same_profile, update_mask, before_hash, fix_id, base_seen_at):
    """`other` replaced the candidate's approved base: same profile, same field, the SAME base value, a write that
    may be on Google, and not already settled before the candidate last saw that base (a base seen again after
    `other` finished means the field went back to it — e.g. the owner reverted it — and is still valid). M2.5: a
    write resolved `applied` was seen live at `manual_observed_at`, so a base seen before THAT is replaced too."""
    return and_(same_profile, other.id != fix_id, other.update_mask == update_mask,
                other.before_hash.is_not(None), other.before_hash == before_hash, _maybe_applied(other),
                or_(other.completed_at.is_(None), other.completed_at >= base_seen_at,
                    and_(other.manual_resolution == MANUAL_APPLIED, other.manual_observed_at >= base_seen_at)))


class _ClaimLost(Exception):
    """The execution row is no longer this worker's (lease recovered, claim replaced) — touch nothing, write nothing."""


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
        # M2.5: an unresolved W5 fix keeps its coordination metadata (key, mask, marker, gates, events) however old;
        # resolved fixes and resolution history are never deleted (the database refuses it too).
        deleted = await self._fixes.delete_expired_metadata(now=now, protect=_unreadable_unresolved)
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
        """APPROVED fixes whose time has come -> EXECUTING with a fresh lease.

        P3.7.2, per location, in this order:
          1. BLOCKED — another fix of the location is EXECUTING (any field), or one writing the same field is
             UNKNOWN / ACCEPTED_PENDING_GOOGLE (its write may still land, or is under review, and a second
             full-field write would replace it). The candidate stays APPROVED and due; nothing is recorded.
          2. only then SUPERSEDED — another fix of the same location and field, approved against the same base,
             has an outcome that may have put its write on Google (`_supersedes`): STALE `base_superseded`, with
             no Google call at all. Because blockers come first, an unresolved write never stales the candidate:
             if it later proves `write_not_applied` the candidate proceeds; if it proves applied, the candidate
             goes STALE then (P3.7.2.1).
          3. otherwise -> EXECUTING.
        Blocked fixes are filtered out of the batch (they take no slot). Steps 1-3 are re-made under the location
        row lock (`FOR NO KEY UPDATE SKIP LOCKED`, never waited on), which serialises the claims of one location:
        the only way into EXECUTING is here, and UNKNOWN / ACCEPTED_PENDING_GOOGLE are only reached from
        EXECUTING. The partial unique index `uq_gmb_audit_fixes_executing_location` stays as the backstop.

        M2.4: per Google PROFILE (`_same_profile`), and W5 before its gate is a same-field blocker. Nothing at all
        is claimed without a valid keyring that loads every stored key version (`_claim_keyring`). Per candidate,
        under the location row lock: its live identity (`_claim_identity`; FAILED without a Google call when it
        has none or it changed), then the advisory try-lock on that profile, then steps 1-3 — all in one savepoint
        whose locks are kept until the claim transaction commits (a rolled-back savepoint releases them at once;
        so do a rollback and a dropped connection). `uq_gmb_audit_fixes_executing_resource` is the backstop."""
        now = now or _now()
        kinds = self._enabled_kinds()
        if not kinds:
            return []
        keyring = await self._claim_keyring()
        if keyring is None:
            return []  # fail closed: no claim can be proved not to match an unverifiable stored key
        other, c = aliased(GmbAuditFix), GmbAuditFix
        # Pre-filter so blocked fixes take no batch slot: same row, or the same stored key and version (a match
        # under another version is found under the locks below).
        blocked = exists().where(_write_blocked(
            other, same_profile=_same_profile(other, location_id=c.gmb_location_id, same_key_as=c),
            update_mask=c.update_mask, fix_id=c.id, now=now))
        rows = list(await self._db.scalars(select(GmbAuditFix).where(
            GmbAuditFix.status == APPROVED, GmbAuditFix.next_attempt_at <= now, GmbAuditFix.fix_kind.in_(kinds),
            ~blocked)
            .order_by(GmbAuditFix.next_attempt_at).limit(self._s.gmb_fix_batch_size)
            .with_for_update(skip_locked=True)))
        claimed = []
        for fix in rows:
            token = uuid.uuid4()
            try:
                async with self._db.begin_nested():
                    if not await self._fixes.try_lock_location_for_claim(fix.gmb_location_id):
                        continue  # another transaction is deciding for this location right now: next pass
                    canonical = await self._claim_identity(fix, keyring, now)
                    if canonical is None:
                        continue  # refused (FAILED, no Google call) or not decidable now
                    if not await self._fixes.try_lock_resource_for_claim(canonical):
                        continue  # another transaction is deciding for this Google profile right now: next pass
                    same_profile = _same_profile(other, location_id=fix.gmb_location_id,
                                                 key_pairs=self._key_pairs(keyring, canonical))
                    # Re-decided under the locks (READ COMMITTED: sees every claim committed before they were ours).
                    # Blockers first: a write still in flight never makes the candidate STALE (P3.7.2.1).
                    if await self._db.scalar(select(exists().where(_write_blocked(
                            other, same_profile=same_profile, update_mask=fix.update_mask, fix_id=fix.id, now=now)))):
                        continue
                    superseding = await self._superseding_fix(fix, other, same_profile)
                    if superseding is not None:
                        await self._stale_superseded(fix, superseding, now)
                        continue
                    fix.claim_token, fix.claimed_at = token, now
                    fix.attempt_count += 1
                    await self._fixes.transition(fix, to=EXECUTING, actor=ACTOR_WORKER, code="claimed", now=now)
            except IntegrityError:
                continue  # backstop: another fix of the same location is executing; try again next pass
            claimed.append((fix.id, token))
        return claimed

    # ======================================================================== P3.7.2: superseded base
    def _base_seen_at(self, fix: GmbAuditFix) -> datetime:
        """When the candidate's base was last observed on Google, per kind (see `base_verified_at_approval`)."""
        kind = self._kinds.get(fix.fix_kind)
        if getattr(kind, "base_verified_at_approval", False) and fix.approved_at is not None:
            return fix.approved_at
        return fix.created_at

    async def _superseding_fix(self, fix: GmbAuditFix, other, same_profile) -> uuid.UUID | None:
        if not fix.before_hash:
            return None  # no recorded base to compare: never STALE on that account
        return await self._db.scalar(select(other.id).where(_supersedes(
            other, same_profile=same_profile, update_mask=fix.update_mask, before_hash=fix.before_hash,
            fix_id=fix.id, base_seen_at=self._base_seen_at(fix))).order_by(other.created_at).limit(1))

    # ======================================================================== M2.4: profile identity
    async def _claim_keyring(self) -> ResourceKeyring | None:
        """The keyring claims may use, or None (logged, CRITICAL, reason code only): the configuration must be valid
        and load EVERY version any stored key was derived with — a key under a missing version can't be matched, so
        no claim could be shown not to conflict with it (fail closed for all claims, decision D11)."""
        try:
            keyring = ResourceKeyring.from_settings(self._s)
            stored = await stored_key_versions(self._db)
            keyring.require_versions(version_label(number) for number, _ in stored)
        except ResourceKeyConfigError as exc:
            logger.critical("gmb_fix.claims_refused", extra={"reason": exc.code})
            return None
        return keyring

    @staticmethod
    def _key_pairs(keyring: ResourceKeyring, canonical: str) -> list[tuple[int, str]]:
        """(stored version number, digest) of the live resource under every accepted version."""
        return [(version_number(key.version), key.digest) for key in keyring.candidate_keys(canonical)]

    async def _claim_identity(self, fix: GmbAuditFix, keyring: ResourceKeyring, now: datetime) -> str | None:
        """The candidate's live canonical resource, read from its location row (locked by the caller, so it can't
        change before the claim commits). None when it must not be claimed: no live identity (FAILED
        `LOCATION_CONTENT_EXPIRED`, as execution would), an invalid one (FAILED `location_identity_invalid`), a
        stored key that no longer matches it (FAILED `resource_changed`) — all without a Google call — or a stored
        key this keyring can't check (left as it is; `_claim_keyring` makes that unreachable)."""
        resource, expires = (await self._db.execute(select(
            GmbLocation.google_location_resource, GmbLocation.google_content_expires_at).where(
            GmbLocation.id == fix.gmb_location_id))).one()
        if resource is None or (expires is not None and expires <= now):
            await self._refuse_at_claim(fix, LOCATION_CONTENT_EXPIRED, now)
            return None
        try:
            canonical = canonical_location_resource(resource)
            stored = stored_resource_key(fix.resource_key, fix.resource_key_version)
            if stored is not None and not keyring.matches(canonical, stored):
                await self._refuse_at_claim(fix, RESOURCE_CHANGED, now)
                return None
        except InvalidLocationResource:
            await self._refuse_at_claim(fix, LOCATION_IDENTITY_INVALID, now)
            return None
        except ResourceKeyConfigError as exc:
            logger.critical("gmb_fix.claim_identity_unverifiable", extra={"fix_id": str(fix.id), "reason": exc.code})
            return None
        return canonical

    async def _refuse_at_claim(self, fix: GmbAuditFix, code: str, now: datetime) -> None:
        """Never claimed, never sent: FAILED with `code` (not retryable — the approval was for another identity or
        none can be established), no attempt used, no Google call."""
        fix.failure_code, fix.failure_retryable = code, False
        await self._finish(fix, to=FAILED, code=code, now=now)
        logger.warning("gmb_fix.claim_refused", extra={"fix_id": str(fix.id), "fix_kind": fix.fix_kind, "code": code})

    def _execution_identity(self, fix: GmbAuditFix, location) -> tuple[ResourceKeyring, str]:
        """Execution re-check of the profile identity against the location as re-read by `_context` (step 2),
        before any Google call: the keyring, and the live canonical resource."""
        try:
            keyring = ResourceKeyring.from_settings(self._s)
        except ResourceKeyConfigError:
            raise _Requeue("resource_keys_unavailable", timedelta(minutes=5), consume_attempt=False) from None
        try:
            canonical = canonical_location_resource(location.google_location_resource)
            stored = stored_resource_key(fix.resource_key, fix.resource_key_version)
            if stored is not None and not keyring.matches(canonical, stored):
                raise _Fail(RESOURCE_CHANGED)
        except InvalidLocationResource:
            raise _Fail(LOCATION_IDENTITY_INVALID) from None
        except ResourceKeyConfigError:
            raise _Requeue("resource_keys_unavailable", timedelta(minutes=5), consume_attempt=False) from None
        return keyring, canonical

    # ======================================================================== M2.4: the checked claim
    async def _check_unresolved_writes(self, fix: GmbAuditFix, raw, obs: Observation, *, keyring: ResourceKeyring,
                                       canonical: str, now: datetime) -> list:
        """Called after the candidate's own fresh read showed its base value (Match.BEFORE), before anything is
        validated or written. Two conditions of this profile and field can hold the write back:

        1. an UNRESOLVED W5 fix (M2.4):
           * before its gate -> requeue, nothing written, no attempt used (the claim should have held it back);
           * gate open -> the CHECKED CLAIM: this read must show the profile's identity, a readable pending flag and
             no pending edits (an absent flag counts as false here). Pending edits -> requeue (6 h, no attempt
             used) and, past the W5 fix's escalation horizon, `manual_resolution_required`; an ambiguous read ->
             requeue (30 min, no attempt used);
        2. a fix resolved `not_applied` whose post-resolution gate is still open (M3, owner decision): the read must
           show `hasPendingEdits` EXPLICITLY false. True -> requeue (6 h, no attempt used); absent -> "unconfirmed",
           requeue (30 min, no attempt used); explicitly false -> this attempt may go on, and the gates it satisfied
           are RETURNED, never recorded here (N1): `_start_write` records them cleared only in the transaction that
           commits the write-start marker. Anything that stops the attempt before that (validation, dry run, edit
           budget, a lost claim, a failed commit) leaves every gate open, so the next attempt reads Google again and
           needs an explicit false again.
        Nothing else is consulted: no cached read, no proposal-time snapshot, no other account's reconciliation."""
        other = aliased(GmbAuditFix)
        same_profile = _same_profile(other, location_id=fix.gmb_location_id, key_pairs=self._key_pairs(keyring, canonical))
        same_field = and_(same_profile, other.id != fix.id, other.update_mask == fix.update_mask)
        unresolved = (await self._db.execute(select(
            other.id, _w5_gate_open(other, now).label("gate_open"), _pending_origin(other).label("pending_origin"),
            other.google_request_started_at, other.pending_recheck_until).where(
            same_field, _unreadable_unresolved(other)))).all()
        gated = list((await self._db.execute(select(other.id, other.status).where(
            same_field, _post_resolution_gate(other)))).all())
        if not unresolved and not gated:
            return []
        if not all(row.gate_open for row in unresolved):
            raise _Requeue("write_unresolved", timedelta(minutes=5), consume_attempt=False)
        verdict = self._checked_read(raw, obs, canonical, explicit_false=bool(gated))
        if verdict == "ambiguous":
            logger.warning("gmb_fix.checked_claim_ambiguous", extra={"fix_id": str(fix.id), "fix_kind": fix.fix_kind})
            raise _Requeue("checked_claim_ambiguous", CHECKED_CLAIM_AMBIGUOUS_DELAY, consume_attempt=False)
        if verdict == "pending":
            for row in unresolved:
                horizon = (row.pending_recheck_until if row.pending_origin
                           else row.google_request_started_at + UNKNOWN_ORIGIN_ESCALATION)
                if horizon is not None and now >= horizon:
                    await self._escalate(row.id, fix, now)
            logger.warning("gmb_fix.checked_claim_pending_edits", extra={"fix_id": str(fix.id),
                                                                         "fix_kind": fix.fix_kind})
            raise _Requeue("checked_claim_pending_edits", CHECKED_CLAIM_PENDING_DELAY, consume_attempt=False)
        if verdict == "unconfirmed":
            logger.warning("gmb_fix.post_resolution_pending_unconfirmed", extra={"fix_id": str(fix.id),
                                                                                 "fix_kind": fix.fix_kind})
            raise _Requeue("post_resolution_pending_unconfirmed", POST_RESOLUTION_UNCONFIRMED_DELAY,
                           consume_attempt=False)
        return gated  # explicitly false: satisfied for THIS attempt only (recorded by `_start_write`, N1)

    async def _start_write(self, fix: GmbAuditFix, token: uuid.UUID, gated: list, observed_at: datetime) -> None:
        """N1: the ONE transaction that commits, before the real Google write, both the durable write-start marker and
        the clearing of every post-resolution gate this attempt's fresh read satisfied (`gated`). Nothing is recorded
        cleared otherwise: a requeue or failure before this point leaves the gates open, and the next attempt must
        read Google and see an explicit false again.

        The fix row is locked (FOR UPDATE) by this transaction since `_load_claimed`, so the lease sweep and other
        claims (both SKIP LOCKED) can't have moved it; the claim is still re-read and checked here so that a worker
        that no longer owns it records nothing and writes nothing. If the commit fails, neither the marker nor any
        gate event exists and no write is sent (the write only follows a successful commit). The event's timestamp
        is the time of the read that showed the explicit false (`observed_at`); its `related_fix_id` is this waiting
        fix, so exactly this fix's clearings can be reopened later (`_reopen_gates`). A gate found already cleared is
        left alone: that clearing is not this fix's."""
        current = (await self._db.execute(select(GmbAuditFix.status, GmbAuditFix.claim_token).where(
            GmbAuditFix.id == fix.id))).one()
        if current.status != EXECUTING or current.claim_token != token:
            raise _ClaimLost()
        fix.google_request_started_at = _now()
        for row in gated:
            target = aliased(GmbAuditFix)
            if not await self._db.scalar(select(_pending_gate_cleared(target)).where(target.id == row.id)):
                self._db.add(GmbAuditFixEvent(fix_id=row.id, from_status=row.status, to_status=row.status,
                                              actor=ACTOR_SYSTEM, code=PENDING_GATE_CLEARED, created_at=observed_at,
                                              related_fix_id=fix.id))
                logger.info("gmb_fix.pending_gate_cleared", extra={
                    "fix_id": str(row.id), "waiting_fix_id": str(fix.id), "observed_at": observed_at.isoformat()})
        await self._db.commit()  # marker + gate clearing, atomically, BEFORE the write

    async def _reopen_gates(self, fix: GmbAuditFix, reason: str) -> int:
        """The write of `fix` whose start cleared post-resolution gates is now known NOT to be on Google: R1 — Google
        definitively refused it; M3 follow-up — reconciliation proved it not applied (`write_not_applied`). Reopens
        EXACTLY this fix's outstanding clearings: per resolved fix, `pending_gate_cleared` events attributed to `fix`
        (`related_fix_id`) minus the `pending_gate_reopened` events already attributed to it — one appended
        `pending_gate_reopened` (same attribution) for each. Never another waiting fix's clearing, never an
        unattributed (pre-attribution) one; history stays append-only. Idempotent: once balanced, a repeat appends
        nothing. Runs in the transaction of the requeue / failure that ends the attempt, so both commit or neither
        does. Never for an ambiguous outcome (5xx / timeout / failed read-back -> UNKNOWN): that write may be on
        Google. Returns the number of events appended."""
        event = GmbAuditFixEvent
        rows = (await self._db.execute(
            select(event.fix_id, GmbAuditFix.status,
                   func.count().filter(event.code == PENDING_GATE_CLEARED).label("cleared"),
                   func.count().filter(event.code == PENDING_GATE_REOPENED).label("reopened"))
            .join(GmbAuditFix, GmbAuditFix.id == event.fix_id)
            .where(event.related_fix_id == fix.id, event.code.in_((PENDING_GATE_CLEARED, PENDING_GATE_REOPENED)))
            .group_by(event.fix_id, GmbAuditFix.status).order_by(event.fix_id))).all()
        appended = 0
        for row in rows:
            for _ in range(row.cleared - row.reopened):
                self._db.add(GmbAuditFixEvent(fix_id=row.fix_id, from_status=row.status, to_status=row.status,
                                              actor=ACTOR_SYSTEM, code=PENDING_GATE_REOPENED, related_fix_id=fix.id))
                appended += 1
                logger.warning("gmb_fix.pending_gate_reopened", extra={
                    "fix_id": str(row.fix_id), "waiting_fix_id": str(fix.id), "reason": reason})
        if appended:
            await self._db.flush()
        return appended

    @staticmethod
    def _checked_read(raw, obs: Observation, canonical: str, *, explicit_false: bool = False) -> str:
        """"clear" only when the read names this profile, carries a `metadata` object whose `hasPendingEdits` is a
        boolean false — or, unless `explicit_false` (the M3 post-resolution gate), absent (Google omits a false flag)
        — and the kind saw no pending edits; "pending" when edits are pending; "unconfirmed" when `explicit_false`
        and the flag is absent; "ambiguous" for anything else — never read as clear."""
        if not isinstance(raw, dict):
            return "ambiguous"
        try:
            if canonical_location_resource(raw.get("name")) != canonical:
                return "ambiguous"
        except InvalidLocationResource:
            return "ambiguous"
        metadata = raw.get("metadata")
        if not isinstance(metadata, dict):
            return "ambiguous"
        present = "hasPendingEdits" in metadata
        flag = metadata.get("hasPendingEdits", False)
        if not isinstance(flag, bool):
            return "ambiguous"
        if flag or obs.pending:
            return "pending"
        if explicit_false and not present:
            return "unconfirmed"
        return "clear"

    async def _escalate(self, w5_id: uuid.UUID, waiting: GmbAuditFix, now: datetime) -> None:
        """The W5 write still can't be told apart from pending edits after its horizon: an operator must resolve it
        (M2.5). Logged every time (ids only); one `manual_resolution_required` event on the W5 fix, its status
        unchanged. Nothing is released."""
        logger.error("gmb_fix.manual_resolution_required", extra={"fix_id": str(w5_id), "waiting_fix_id": str(waiting.id),
                                                                  "fix_kind": waiting.fix_kind})
        recorded = await self._db.scalar(select(exists().where(
            GmbAuditFixEvent.fix_id == w5_id, GmbAuditFixEvent.code == MANUAL_RESOLUTION_REQUIRED)))
        if not recorded:
            status = await self._db.scalar(select(GmbAuditFix.status).where(GmbAuditFix.id == w5_id))
            self._db.add(GmbAuditFixEvent(fix_id=w5_id, from_status=status, to_status=status, actor=ACTOR_SYSTEM,
                                          code=MANUAL_RESOLUTION_REQUIRED))
            await self._db.flush()

    async def _stale_superseded(self, fix: GmbAuditFix, superseding: uuid.UUID, now: datetime) -> None:
        """No Google read or write: the owner reviews a new proposal against the field as it is now."""
        fix.claim_token, fix.next_attempt_at = None, None
        fix.failure_code = BASE_SUPERSEDED
        await self._fixes.transition(fix, to=STALE, actor=ACTOR_SYSTEM, code=BASE_SUPERSEDED, now=now)
        logger.warning("gmb_fix.base_superseded", extra={"fix_id": str(fix.id), "fix_kind": fix.fix_kind,
                                                         "superseded_by": str(superseding)})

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
            # M3 follow-up: a fresh, well-formed read still shows exactly the original value, nothing pending, a full
            # window after the write started — proven not applied. The post-resolution gates its write start cleared
            # are reopened in this same transaction as the terminal transition. While UNKNOWN they stay cleared.
            await self._reopen_gates(fix, "write_not_applied")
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
            await self._execute(fix, now, token)
        except _ClaimLost:
            logger.warning("gmb_fix.claim_lost_before_write", extra={"fix_id": str(fix.id), "fix_kind": fix.fix_kind,
                                                                     "status": fix.status})
            return "lost_claim"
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

    async def _execute(self, fix: GmbAuditFix, now: datetime, token: uuid.UUID) -> None:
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
        keyring, canonical = self._execution_identity(fix, location)  # M2.4: before any Google call
        bare = _bare_location_resource(location.google_location_resource)
        state = {"token": await self._token(account)}

        try:
            obs, raw = await self._observe(kind, account, state, bare)
        except (_Fail, _Requeue):
            raise
        except Exception as exc:  # noqa: BLE001
            raise self._classify(exc) from None
        observed_at = _now()  # N1: when this attempt's own fresh read was made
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
        # M2.4: a W5 write of this profile and field -> only a checked claim may go on (never written otherwise).
        # M3 / N1: the post-resolution gates this read satisfied are recorded only with the write-start marker.
        gated = await self._check_unresolved_writes(fix, raw, obs, keyring=keyring, canonical=canonical, now=now)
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
        # Durable BEFORE the write: a crash from here on is resolved by reading. N1: the gates this attempt satisfied
        # are recorded cleared in this same commit, never earlier.
        await self._start_write(fix, token, gated, observed_at)
        await self._db.refresh(fix, with_for_update=True)
        # P3.7.2: that commit released the row lock, so re-check under the new one that this worker still owns the
        # execution before the only call that may change Google. The lease sweep may have moved the fix on
        # (-> UNKNOWN, which hands the location to other fields) or its claim been replaced: then write nothing and
        # touch nothing. A kind no longer enabled requeues it; nothing was sent, so the marker is reset.
        if fix.status != EXECUTING or fix.claim_token != token:
            raise _ClaimLost()
        if not kind.enabled(self._s):
            await self._reopen_gates(fix, "fix_disabled")  # nothing sent (R1)
            raise _Requeue("fix_disabled", timedelta(minutes=5), consume_attempt=False)
        # R1: every DEFINITIVE refusal below (nothing reached Google) reopens the post-resolution gates this attempt's
        # write-start cleared, so no later attempt can skip a fresh explicit-false read; an ambiguous one never does.
        try:
            await self._call(account, state, lambda t: kind.write(
                self._google, access_token=t, location_resource=bare, fix=fix, validate_only=False, prepared=prepared))
        except _Fail:  # the write call itself refused before Google applied anything (auth, preparation)
            await self._reopen_gates(fix, "write_refused")
            raise
        except GoogleAuthExpiredError:
            # Only `_call`'s ONE retry, after a forced refresh, can raise this here: Google answered the retried write
            # with a received HTTP 401 as well (`_raise_classified`; a timeout, transport error, malformed answer or
            # failed refresh is never this type). Owner decision: a 401 is an authorisation refusal — definitive, as
            # in `_call`'s already-refreshed branch. No further retry.
            await self._reopen_gates(fix, "write_unauthorized")
            raise _Fail("google_auth_failed") from None
        except GoogleRateLimitedError as exc:  # a 429 changed nothing
            fix.google_request_started_at = None
            await self._reopen_gates(fix, "rate_limited")
            raise self._classify(exc) from None
        except (GoogleInvalidRequestError, GooglePermissionDeniedError, GoogleResourceNotFoundError,
                GoogleOAuthGrantInvalidError) as exc:
            await self._reopen_gates(fix, "write_rejected")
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
