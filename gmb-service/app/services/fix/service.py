"""GMB-AUTOFIX-P2: owner-facing business-description fixes (API side). The worker (`executor.py`) does the write.

Rules (owner decisions D2, D5, D6):
  * Only Action Center items for the description checks (`DESCRIPTION_CHECKS`) can get a fix, and only while
    `GMB_FIX_ENABLED` is on. Reads, reject and cancel always work, so an owner can see and stop their own fixes.
  * AI proposals need an active paid entitlement (fail closed) and a unit of the location's monthly quota. The
    unit is reserved in the same transaction as the row, under a row lock on the location, BEFORE the provider is
    called — so every provider call counts (failures and regenerations included). Owner-written text and owner
    edits never count; approval and execution never count.
  * Approval needs the version the owner saw, the SHA-256 of the exact text they approved and `consent: true`,
    plus an active paid entitlement again. The text is re-validated. An expired proposal cannot be approved.
  * Nothing here calls Google except one read of the current profile when a proposal is created.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy.exc import IntegrityError

from app.core.account_restriction import AccountRestrictedException, restriction_gate
from app.models.gmb_audit_fix import (
    ACTOR_OWNER,
    ACTOR_SYSTEM,
    APPROVED,
    CANCELLED,
    EXPIRED,
    FAILED,
    FIX_KIND_DESCRIPTION,
    GENERATING,
    PROPOSED,
    REJECTED,
    SOURCE_AI,
    SOURCE_OWNER,
    STALE,
    SUPERSEDED,
    GmbAuditFix,
)
from app.services.fix.description import (
    DESCRIPTION_CHECKS,
    PROMPT_VERSION,
    DescriptionGenerator,
    FactsUnavailable,
    content_hash,
    normalize,
    validate_description,
    validation_facts,
)
from app.repositories.gmb_audit_fix_repository import DETACHED_GOOGLE_USER_PREFIX
from app.services.fix.entitlement import require_paid_plan
from app.services.fix.resource_key import (
    InvalidLocationResource,
    ResourceKey,
    ResourceKeyConfigError,
    ResourceKeyring,
    key_columns,
    stored_resource_key,
)
from app.services.google_client import GoogleAuthExpiredError, GoogleBusinessProfileClient
from app.services.location_service import _bare_location_resource
from sendlo_shared.account_restrictions import AccountRestricted, RestrictionUnavailableException, RestrictionUnknown
from sendlo_shared.exceptions import (
    AppException,
    ConflictException,
    ExternalServiceException,
    NotFoundException,
    RateLimitException,
    ValidationException,
)
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.fixes")

CONSENT_TEXT_VERSION = "fix-consent-1"
PROPOSAL_LIMIT_REACHED = "PROPOSAL_LIMIT_REACHED"
#: Failure codes an owner may retry: the same consented value is sent again. Only codes the worker records as
#: `failure_retryable=True`; a Sendlo-side OAuth misconfiguration is retried by the worker itself (bounded) and
#: surfaces as `attempts_exhausted` (audit L2), never as a permanent failure.
RETRYABLE_FAILURES = frozenset({"rate_limited", "google_unavailable", "attempts_exhausted", "restriction_unknown",
                                "lease_expired", "edit_budget"})


def _conflict(message: str, code: str, **extra) -> ConflictException:
    return ConflictException(message, errors=[{"code": code, "message": message, **extra}])


class ProposalLimitReachedException(RateLimitException):
    error_code = PROPOSAL_LIMIT_REACHED

    def __init__(self, *, limit: int, resets_at: datetime) -> None:
        msg = f"This location has used its {limit} AI proposals for this month."
        super().__init__(msg, errors=[{"code": PROPOSAL_LIMIT_REACHED, "message": msg, "limit": limit,
                                       "resets_at": resets_at.isoformat()}])


class FactsUnavailableException(ExternalServiceException):
    error_code = "FACTS_UNAVAILABLE"

    def __init__(self) -> None:
        msg = "We couldn't read your profile from Google to check the text. Nothing was changed. Try again shortly."
        super().__init__(msg, errors=[{"code": "FACTS_UNAVAILABLE", "message": msg}])


class FixValidationException(ValidationException):
    error_code = "DESCRIPTION_INVALID"


def month_start(now: datetime) -> datetime:
    n = now.astimezone(timezone.utc)
    return n.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def next_month_start(now: datetime) -> datetime:
    s = month_start(now)
    return s.replace(year=s.year + 1, month=1) if s.month == 12 else s.replace(month=s.month + 1)


@dataclass
class Quota:
    used: int
    limit: int
    resets_at: datetime

    def as_dict(self) -> dict:
        return {"used": self.used, "limit": self.limit, "remaining": max(0, self.limit - self.used),
                "resets_at": self.resets_at.isoformat()}


class GmbAuditFixService:
    def __init__(self, *, db, settings, fix_repo, action_repo, location_repo, account_repo, context_repo,
                 owner_service_repo, oauth_service, google_client, redis_client, generator: DescriptionGenerator | None = None,
                 gate=None) -> None:
        self._db = db
        self._settings = settings
        self._fixes = fix_repo
        self._actions = action_repo
        self._locations = location_repo
        self._accounts = account_repo
        self._contexts = context_repo
        self._owner_services = owner_service_repo
        self._oauth = oauth_service
        self._google = google_client
        self._redis = redis_client
        self._generator = generator or DescriptionGenerator(settings=settings)
        self._gate = gate or restriction_gate

    # ------------------------------------------------------------------ helpers
    def _require_enabled(self) -> None:
        if not self._settings.gmb_fix_enabled:
            raise _conflict("Fixing your Google profile from Sendlo isn't switched on yet.", "FIX_DISABLED")

    def _require_resource_keys(self, *, code: str = "FIX_DISABLED",
                               message: str = "Fixing your Google profile from Sendlo isn't switched on yet.") -> ResourceKeyring:
        """GMB-AUTOFIX M2.1: a new proposal needs a valid resource-key configuration. Missing or invalid -> the
        existing "switched off" refusal, before anything is read or stored. Logs a reason code only, never a secret."""
        try:
            return ResourceKeyring.from_settings(self._settings)
        except ResourceKeyConfigError as exc:
            logger.error("gmb_fix.resource_key_unavailable", extra={"reason": exc.code})
            raise _conflict(message, code) from None

    @staticmethod
    def _location_key(keyring: ResourceKeyring, location) -> ResourceKey:
        """GMB-AUTOFIX M2.3: the current-version key of the location's Google profile, derived from the
        authoritative `gmb_locations` row loaded for this request (never a cached copy). A resource that is not a
        valid Google location refuses the proposal before any Google call — the raw value is never logged."""
        try:
            return keyring.current_key(location.google_location_resource)
        except InvalidLocationResource:
            logger.error("gmb_fix.location_identity_invalid", extra={"location_id": str(location.id)})
            raise _conflict("Sendlo couldn't confirm this location's Google profile; open your locations again to "
                            "refresh it.", "LOCATION_IDENTITY_INVALID") from None

    @staticmethod
    def _require_same_identity(keyring: ResourceKeyring, fix: GmbAuditFix, location, *, code: str = "FIX_DISABLED",
                               message: str = "Fixing your Google profile from Sendlo isn't switched on yet.") -> None:
        """GMB-AUTOFIX M2.3: an existing fix must still describe the location's CURRENT Google profile. Its stored
        key is compared, under the secret version it was derived with, against the authoritative location row;
        a different profile -> 409 RESOURCE_CHANGED, before any Google call. The stored key is never changed. A
        fix created before keys existed (both columns NULL) has nothing to compare. A version whose secret is no
        longer loaded is a configuration error: the existing "switched off" refusal, never a fallback."""
        try:
            stored = stored_resource_key(fix.resource_key, fix.resource_key_version)
            if stored is None:
                return
            same = keyring.matches(location.google_location_resource, stored)
        except ResourceKeyConfigError as exc:
            logger.error("gmb_fix.resource_key_unavailable", extra={"reason": exc.code, "fix_id": str(fix.id)})
            raise _conflict(message, code) from None
        except InvalidLocationResource:
            logger.error("gmb_fix.location_identity_invalid", extra={"location_id": str(location.id)})
            raise _conflict("Sendlo couldn't confirm this location's Google profile; open your locations again to "
                            "refresh it.", "LOCATION_IDENTITY_INVALID") from None
        if not same:
            logger.warning("gmb_fix.resource_changed", extra={"fix_id": str(fix.id)})
            raise _conflict("This location now points to a different Google profile than this fix was made for. "
                            "Create a new proposal.", "RESOURCE_CHANGED")

    @staticmethod
    def _require_description(fix: GmbAuditFix) -> None:
        """GMB-AUTOFIX P3.5: these description-only operations never touch another kind of fix (a SERVICE_ITEMS
        proposal has its own approval; editing or regenerating it as a description would corrupt it). Description
        fixes are unaffected."""
        if fix.fix_kind != FIX_KIND_DESCRIPTION:
            raise _conflict("This operation is only for business-description fixes.", "FIX_KIND_MISMATCH")

    async def _require_not_restricted(self, user_id: uuid.UUID) -> None:
        try:
            await self._gate.require_allowed(user_id)
        except AccountRestricted:
            raise AccountRestrictedException() from None
        except RestrictionUnknown:
            raise RestrictionUnavailableException() from None

    async def quota(self, location_id: uuid.UUID, now: datetime | None = None) -> Quota:
        now = now or datetime.now(timezone.utc)
        used = await self._fixes.count_ai_requests(location_id=location_id, since=month_start(now))
        return Quota(used=used, limit=self._settings.gmb_fix_proposals_per_location_per_month,
                     resets_at=next_month_start(now))

    async def get(self, *, user_id: uuid.UUID, fix_id: uuid.UUID, lock: bool = False) -> GmbAuditFix:
        fix = await self._fixes.get_owned(fix_id=fix_id, user_id=user_id, lock=lock)
        if fix is None:
            raise NotFoundException("Fix not found")
        return fix

    async def _live_owned_location(self, *, user_id: uuid.UUID, location_id: uuid.UUID, now: datetime | None = None):
        """The caller's location and account, or 404 — also for an account removed by account deletion (its
        identity is detached; retained history is reachable by nobody, even with an unexpired access token)."""
        location = await self._locations.get_owned_by_user(location_id=location_id, user_id=user_id, now=now)
        account = await self._accounts.get_by_id(location.gmb_account_id) if location is not None else None
        if location is None or account is None or (account.google_user_id or "").startswith(DETACHED_GOOGLE_USER_PREFIX):
            raise NotFoundException("Google Business Profile location not found")
        return location, account

    async def history(self, *, user_id: uuid.UUID, location_id: uuid.UUID, offset: int,
                      limit: int) -> tuple[list[GmbAuditFix], int, Quota]:
        await self._live_owned_location(user_id=user_id, location_id=location_id)
        rows, total = await self._fixes.list_owned(user_id=user_id, location_id=location_id, offset=offset, limit=limit)
        return rows, total, await self.quota(location_id)

    async def _eligible_location(self, *, user_id: uuid.UUID, location_id: uuid.UUID, now: datetime):
        location, account = await self._live_owned_location(user_id=user_id, location_id=location_id, now=now)
        if not account.connected:
            raise _conflict("The Google account for this location is not connected; reconnect it first.",
                            "ACCOUNT_DISCONNECTED")
        if location.google_location_resource is None:
            raise _conflict("Google Business Profile data for this location has expired; open your locations "
                            "again to refresh it.", "LOCATION_CONTENT_EXPIRED")
        if location.is_verified is not True:
            raise _conflict("Google only accepts profile changes for verified profiles.", "PROFILE_NOT_VERIFIED")
        return location, account

    async def _read_google(self, *, account, location) -> dict:
        bare = _bare_location_resource(location.google_location_resource)
        token = await self._oauth.get_valid_access_token(account)
        try:
            return await self._google.get_location_profile(access_token=token, location_resource=bare)
        except GoogleAuthExpiredError:
            token = await self._oauth.force_refresh_access_token(account)
            return await self._google.get_location_profile(access_token=token, location_resource=bare)

    async def _validation_facts(self, *, account, location, before_value: str | None):
        """The same facts the worker validates with (audit M3): a fresh Google read + the recorded before-value +
        the owner's Sendlo data. Fails safely (502 FACTS_UNAVAILABLE) when Google's facts can't be read — text is
        never accepted on fewer facts than the worker will apply. Google errors (409 GOOGLE_AUTH_FAILED, 502, …)
        propagate unchanged; nothing is approved or saved."""
        google_location = await self._read_google(account=account, location=location)
        try:
            return validation_facts(google_location, before_value=before_value,
                                    context=await self._contexts.get_by_location_id(location.id),
                                    owner_services=await self._owner_services.list_active_for_location(location.id))
        except FactsUnavailable:
            raise FactsUnavailableException() from None

    def _new_fix(self, *, user_id, action, location_id, source: str, now: datetime, before: str,
                 idempotency_key: str | None, resource_key: ResourceKey) -> GmbAuditFix:
        s = self._settings
        return GmbAuditFix(
            **key_columns(resource_key),  # M2.3: key + version, together, from the row's creation on
            id=uuid.uuid4(), user_id=user_id, gmb_location_id=location_id, action_id=action.id,
            source_audit_id=action.last_audit_id, check_id=action.check_id, fix_kind=FIX_KIND_DESCRIPTION,
            status=GENERATING if source == SOURCE_AI else PROPOSED, version=1, proposal_source=source,
            ai_requested_at=now if source == SOURCE_AI else None, prompt_version=PROMPT_VERSION if source == SOURCE_AI else None,
            update_mask=GoogleBusinessProfileClient.DESCRIPTION_UPDATE_MASK, before_value=before, before_hash=content_hash(before),
            idempotency_key=idempotency_key, attempt_count=0,
            proposal_expires_at=now + timedelta(days=s.gmb_fix_proposal_max_age_days),
            content_expires_at=now + timedelta(days=s.gmb_fix_content_retention_days),
            metadata_expires_at=now + timedelta(days=s.gmb_fix_metadata_retention_days),
            created_at=now, updated_at=now,
        )

    # ------------------------------------------------------------------ create / regenerate
    async def create(self, *, user_id: uuid.UUID, action_id: uuid.UUID, source: str, text: str | None,
                     idempotency_key: str | None) -> tuple[GmbAuditFix, bool]:
        """Returns `(fix, created)`. An idempotent replay returns the original fix with `created=False`."""
        self._require_enabled()
        keyring = self._require_resource_keys()
        if source not in (SOURCE_AI, SOURCE_OWNER):
            raise ValidationException("Unknown proposal source", errors=[{"field": "source", "code": "INVALID_SOURCE"}])
        action = await self._actions.get_owned(action_id=action_id, user_id=user_id)
        if action is None:
            raise NotFoundException("Action not found")
        now = datetime.now(timezone.utc)
        # Ownership (incl. a deleted/detached account -> 404) and location eligibility are checked BEFORE any
        # idempotent replay (audit L1): a known key never returns a fix to a caller who could not create it now.
        location, account = await self._eligible_location(user_id=user_id, location_id=action.gmb_location_id, now=now)
        resource_key = self._location_key(keyring, location)  # M2.3: before any Google call
        if idempotency_key:
            existing = await self._fixes.get_by_idempotency(user_id=user_id, key=idempotency_key)
            if existing is not None:
                if existing.action_id != action_id:
                    raise _conflict("This idempotency key was already used for another request.", "IDEMPOTENCY_KEY_REUSED")
                # M2.3: a replay returns the original fix unchanged — its key is never rewritten — and only while
                # it still describes this location's current Google profile.
                self._require_same_identity(keyring, existing, location)
                # Re-read through the owner-scoped query (same rules as GET /gmb/fixes/{id}).
                return await self.get(user_id=user_id, fix_id=existing.id), False
        if action.check_id not in DESCRIPTION_CHECKS:
            raise _conflict("Sendlo can't fix this item from the Action Center.", "FIX_NOT_AVAILABLE")
        if action.verification == "VERIFIED_FIXED" or action.status == "DISMISSED":
            raise _conflict("This item is closed.", "FIX_NOT_AVAILABLE")
        await self._require_not_restricted(user_id)
        if source == SOURCE_AI:
            if self._settings.gmb_fix_ai_provider == "none":
                raise _conflict("AI proposals are not available right now. You can write the description yourself.",
                                "AI_UNAVAILABLE")
            await require_paid_plan(self._redis, user_id)
        active = await self._fixes.get_active_for_action(action.id)
        if active is not None:
            raise _conflict("A fix for this item is already in progress.", "FIX_ALREADY_ACTIVE", fix_id=str(active.id))

        google_location = await self._read_google(account=account, location=location)
        current = normalize(((google_location or {}).get("profile") or {}).get("description") if isinstance(google_location, dict) else "")
        try:
            # At creation the before-value IS Google's current description, so these are the worker's facts too.
            facts = validation_facts(google_location, before_value=current,
                                     context=await self._contexts.get_by_location_id(location.id),
                                     owner_services=await self._owner_services.list_active_for_location(location.id))
        except FactsUnavailable:
            raise FactsUnavailableException() from None

        if source == SOURCE_OWNER:
            result = validate_description(text, facts)
            if not result.ok:
                raise FixValidationException("The description doesn't meet Google's or Sendlo's rules.",
                                             errors=result.errors())
            fix = self._new_fix(user_id=user_id, action=action, location_id=location.id, source=SOURCE_OWNER, now=now,
                                before=normalize(facts.current_description), idempotency_key=idempotency_key,
                                resource_key=resource_key)
            fix.proposed_value = normalize(text)
            await self._insert(fix, actor=ACTOR_OWNER, code="owner_text")
            await self._db.commit()
            return fix, True

        fix = self._new_fix(user_id=user_id, action=action, location_id=location.id, source=SOURCE_AI, now=now,
                            before=normalize(facts.current_description), idempotency_key=idempotency_key,
                            resource_key=resource_key)
        await self._reserve_and_insert(fix, location_id=location.id, now=now)
        await self._db.commit()  # the quota unit is spent from here on, whatever the provider does
        await self._generate_into(fix, facts)
        return fix, True

    async def regenerate(self, *, user_id: uuid.UUID, fix_id: uuid.UUID) -> GmbAuditFix:
        """A new AI proposal replacing a PROPOSED, FAILED-at-generation or STALE fix (counts against the quota)."""
        self._require_enabled()
        keyring = self._require_resource_keys()
        old = await self.get(user_id=user_id, fix_id=fix_id, lock=True)
        self._require_description(old)
        regenerable = old.status in (PROPOSED, STALE) or (old.status == FAILED and old.approved_at is None)
        if not regenerable:
            raise _conflict("This fix can't be regenerated in its current state.", "INVALID_STATUS_TRANSITION")
        if self._settings.gmb_fix_ai_provider == "none":
            raise _conflict("AI proposals are not available right now.", "AI_UNAVAILABLE")
        action = await self._actions.get_owned(action_id=old.action_id, user_id=user_id) if old.action_id else None
        if action is None:
            raise _conflict("The Action Center item for this fix no longer exists.", "FIX_NOT_AVAILABLE")
        now = datetime.now(timezone.utc)
        location, account = await self._eligible_location(user_id=user_id, location_id=old.gmb_location_id, now=now)
        # M2.3: the fix being replaced must still describe this location's current Google profile (its own key is
        # left as it is); the new proposal gets the current key. Both before any Google call, quota or change.
        self._require_same_identity(keyring, old, location)
        resource_key = self._location_key(keyring, location)
        await self._require_not_restricted(user_id)
        await require_paid_plan(self._redis, user_id)
        google_location = await self._read_google(account=account, location=location)
        current = normalize(((google_location or {}).get("profile") or {}).get("description") if isinstance(google_location, dict) else "")
        try:
            facts = validation_facts(google_location, before_value=current,
                                     context=await self._contexts.get_by_location_id(location.id),
                                     owner_services=await self._owner_services.list_active_for_location(location.id))
        except FactsUnavailable:
            raise FactsUnavailableException() from None
        if old.status != FAILED:
            await self._fixes.transition(old, to=SUPERSEDED, actor=ACTOR_OWNER, code="regenerated", now=now)
            old.completed_at = now
        fix = self._new_fix(user_id=user_id, action=action, location_id=location.id, source=SOURCE_AI, now=now,
                            before=normalize(facts.current_description), idempotency_key=None,
                            resource_key=resource_key)
        await self._reserve_and_insert(fix, location_id=location.id, now=now)
        await self._db.commit()
        await self._generate_into(fix, facts)
        return fix

    async def _insert(self, fix: GmbAuditFix, *, actor: str, code: str) -> None:
        try:
            async with self._db.begin_nested():
                await self._fixes.add(fix)
        except IntegrityError:
            raise _conflict("A fix for this item is already in progress.", "FIX_ALREADY_ACTIVE") from None
        await self._fixes.record_created(fix, actor=actor, code=code)

    async def _reserve_and_insert(self, fix: GmbAuditFix, *, location_id: uuid.UUID, now: datetime) -> None:
        """Quota check + insert under the location row lock, so concurrent requests can't both take the last unit."""
        limit = self._settings.gmb_fix_proposals_per_location_per_month
        await self._fixes.lock_location(location_id)
        used = await self._fixes.count_ai_requests(location_id=location_id, since=month_start(now))
        if used >= limit:
            raise ProposalLimitReachedException(limit=limit, resets_at=next_month_start(now))
        await self._insert(fix, actor=ACTOR_OWNER, code="ai_requested")

    async def _generate_into(self, fix: GmbAuditFix, facts) -> None:
        outcome = await self._generator.generate(facts)
        now = datetime.now(timezone.utc)
        fix.ai_provider, fix.ai_model = outcome.provider, outcome.model
        fix.prompt_tokens, fix.completion_tokens = outcome.prompt_tokens, outcome.completion_tokens
        fix.validation_codes = outcome.validation_codes or None
        if outcome.ok:
            fix.proposed_value = outcome.text
            await self._fixes.transition(fix, to=PROPOSED, actor=ACTOR_SYSTEM, code="ai_proposed", now=now)
        else:
            fix.failure_code, fix.failure_retryable, fix.completed_at = outcome.failure_code, False, now
            await self._fixes.transition(fix, to=FAILED, actor=ACTOR_SYSTEM, code=outcome.failure_code, now=now)
        await self._db.commit()

    # ------------------------------------------------------------------ owner edits and decisions
    async def _locked_for_change(self, *, user_id, fix_id, expected_version: int | None) -> GmbAuditFix:
        fix = await self.get(user_id=user_id, fix_id=fix_id, lock=True)
        if expected_version is not None and expected_version != fix.version:
            raise _conflict("This fix was changed elsewhere. Reload it and try again.", "VERSION_CONFLICT",
                            current_version=fix.version)
        return fix

    def _check_not_expired(self, fix: GmbAuditFix, now: datetime) -> None:
        if fix.proposal_expires_at is not None and fix.proposal_expires_at <= now:
            raise _conflict("This proposal has expired. Create a new one.", "PROPOSAL_EXPIRED")
        if fix.content_expires_at <= now or fix.content_cleared_at is not None:
            raise _conflict("This proposal has expired. Create a new one.", "PROPOSAL_EXPIRED")

    async def edit(self, *, user_id: uuid.UUID, fix_id: uuid.UUID, text: str, expected_version: int | None) -> GmbAuditFix:
        self._require_enabled()
        fix = await self._locked_for_change(user_id=user_id, fix_id=fix_id, expected_version=expected_version)
        self._require_description(fix)
        if fix.status != PROPOSED:
            raise _conflict("Only a proposal waiting for your approval can be edited.", "INVALID_STATUS_TRANSITION")
        now = datetime.now(timezone.utc)
        self._check_not_expired(fix, now)
        location, account = await self._eligible_location(user_id=user_id, location_id=fix.gmb_location_id, now=now)
        facts = await self._validation_facts(account=account, location=location, before_value=fix.before_value)
        result = validate_description(text, facts)
        if not result.ok:
            raise FixValidationException("The description doesn't meet Google's or Sendlo's rules.", errors=result.errors())
        fix.proposed_value = normalize(text)
        fix.owner_edited = True
        fix.version += 1
        fix.updated_at = now
        await self._db.commit()
        return fix

    async def approve(self, *, user_id: uuid.UUID, fix_id: uuid.UUID, expected_version: int | None,
                      approved_value_hash: str | None, consent: bool | None) -> GmbAuditFix:
        self._require_enabled()
        if consent is not True:
            raise ValidationException("Confirm that Sendlo may publish this exact text to your Google profile.",
                                      errors=[{"field": "consent", "code": "CONSENT_REQUIRED"}])
        if expected_version is None or not approved_value_hash:
            raise ValidationException("The version and text you approved are required.",
                                      errors=[{"field": "expected_version", "code": "APPROVAL_INCOMPLETE"}])
        fix = await self._locked_for_change(user_id=user_id, fix_id=fix_id, expected_version=expected_version)
        self._require_description(fix)
        if fix.status != PROPOSED:
            raise _conflict("Only a proposal waiting for your approval can be approved.", "INVALID_STATUS_TRANSITION")
        now = datetime.now(timezone.utc)
        self._check_not_expired(fix, now)
        if content_hash(fix.proposed_value) != approved_value_hash.lower():
            raise _conflict("The text changed since you reviewed it. Review it again before approving.", "VALUE_CHANGED")
        location, account = await self._eligible_location(user_id=user_id, location_id=fix.gmb_location_id, now=now)
        await self._require_not_restricted(user_id)
        await require_paid_plan(self._redis, user_id)
        facts = await self._validation_facts(account=account, location=location, before_value=fix.before_value)
        result = validate_description(fix.proposed_value, facts)
        if not result.ok:
            raise FixValidationException("The description doesn't meet Google's or Sendlo's rules.", errors=result.errors())
        fix.approved_value = fix.proposed_value
        fix.approved_value_hash = content_hash(fix.approved_value)
        fix.approved_by, fix.approved_at, fix.consent_text_version = user_id, now, CONSENT_TEXT_VERSION
        fix.next_attempt_at, fix.attempt_count = now, 0
        await self._fixes.transition(fix, to=APPROVED, actor=ACTOR_OWNER, code="owner_consent", now=now)
        await self._db.commit()
        return fix

    async def reject(self, *, user_id: uuid.UUID, fix_id: uuid.UUID, expected_version: int | None) -> GmbAuditFix:
        fix = await self._locked_for_change(user_id=user_id, fix_id=fix_id, expected_version=expected_version)
        if fix.status not in (PROPOSED, STALE):
            raise _conflict("Only a proposal can be rejected.", "INVALID_STATUS_TRANSITION")
        now = datetime.now(timezone.utc)
        fix.completed_at = now
        await self._fixes.transition(fix, to=REJECTED, actor=ACTOR_OWNER, code="owner_rejected", now=now)
        await self._db.commit()
        return fix

    async def cancel(self, *, user_id: uuid.UUID, fix_id: uuid.UUID, expected_version: int | None) -> GmbAuditFix:
        fix = await self._locked_for_change(user_id=user_id, fix_id=fix_id, expected_version=expected_version)
        if fix.status not in (PROPOSED, APPROVED, STALE):
            raise _conflict("This fix can't be cancelled now — it may already be on its way to Google.",
                            "FIX_ALREADY_EXECUTING" if fix.status not in (FAILED, REJECTED, CANCELLED, EXPIRED)
                            else "INVALID_STATUS_TRANSITION")
        now = datetime.now(timezone.utc)
        fix.completed_at, fix.next_attempt_at = now, None
        await self._fixes.transition(fix, to=CANCELLED, actor=ACTOR_OWNER, code="owner_cancelled", now=now)
        await self._db.commit()
        return fix

    async def retry(self, *, user_id: uuid.UUID, fix_id: uuid.UUID, expected_version: int | None) -> GmbAuditFix:
        """Re-queues the SAME consented value after a retryable failure. Never for definitive rejections."""
        self._require_enabled()
        fix = await self._locked_for_change(user_id=user_id, fix_id=fix_id, expected_version=expected_version)
        self._require_description(fix)
        if fix.status != FAILED or fix.approved_at is None or not fix.failure_retryable \
                or fix.failure_code not in RETRYABLE_FAILURES:
            raise _conflict("This fix can't be retried.", "NOT_RETRYABLE")
        now = datetime.now(timezone.utc)
        if fix.content_expires_at <= now or fix.content_cleared_at is not None or not fix.approved_value:
            raise _conflict("This fix has expired. Create a new proposal.", "PROPOSAL_EXPIRED")
        await self._eligible_location(user_id=user_id, location_id=fix.gmb_location_id, now=now)
        await self._require_not_restricted(user_id)
        fix.failure_code, fix.failure_retryable, fix.completed_at = None, False, None
        fix.attempt_count, fix.next_attempt_at, fix.google_request_started_at = 0, now, None
        await self._fixes.transition(fix, to=APPROVED, actor=ACTOR_OWNER, code="owner_retry", now=now)
        await self._db.commit()
        return fix
