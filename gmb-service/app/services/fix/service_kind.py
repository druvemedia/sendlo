"""GMB-AUTOFIX P3.6: the SERVICE_ITEMS fix kind — what the shared fix executor needs to run an approved services
proposal. Everything common (claiming, the one-EXECUTING-fix-per-location lock, ownership / account / location /
restriction / verification re-checks, token refresh, the per-location edit budget, the commit of
`google_request_started_at` before the real write, read-only reconciliation) stays in `executor.py`.

Owner decisions this enforces (2026-11-25):
- A: enabled only with BOTH `GMB_FIX_ENABLED` and `GMB_SERVICES_FIX_ENABLED` exactly true; neither enables the other.
- B: one potentially-applied write per approval — `rewrite_if_unchanged = False`: after the write, an unchanged
  read-back is reconciled by READING ONLY; it stays UNKNOWN for `unchanged_window` after the write started, then
  the fix fails `write_not_applied`. The executor never sends a second write once `google_request_started_at` is set.
- C: strict read-back (`service_merge.verify_readback`): success only for an exact match of the expected list;
  anything else after a write fails `readback_mismatch` (`mismatch_fails = True`), never STALE, never success.
- D: the paid plan is re-checked immediately before writing: confirmed inactive -> FAILED `plan_required`; an
  entitlement that can't be read -> retried later WITHOUT consuming an attempt.
- P3.7.1: `unverifiable` — once the stored original list / approved change are cleared (retention) or no longer
  agree with the durable hashes, a read-back can't be judged: reconciliation ends the fix
  `outcome_unverifiable_<reason>` (Google may have applied it) without reading Google.

Immediately before the dry run, from a fresh read: the full-list fingerprint must equal the approved one (STALE
otherwise — through `match`), Google must report the list editable (`service_list_not_editable` FAILED /
editability unknown retried without an attempt), the change is re-validated against fresh facts (P3.3) and merged
(P3.2: every existing item preserved exactly; add-only; fill-only; at most 10 additions). The dry run and the real
write send the same `PreparedWrite.items`.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

from app.models.gmb_audit_fix import FIX_KIND_SERVICE_ITEMS, GmbAuditFix
from app.services.fix.description import FactsUnavailable
from app.services.fix.entitlement import EntitlementUnavailableException, PlanRequiredException, require_paid_plan
from app.services.fix.kinds import (
    FixFail,
    FixRequeue,
    InputsUnavailable,
    MalformedRead,
    Match,
    Observation,
    classify_google_error,
)
from app.services.fix.service_items import read_state
from app.services.fix.service_merge import (
    PreparedWrite,
    Readback,
    Refusal,
    WriteRefused,
    prepare_write,
    services_fingerprint,
    verify_readback,
)
from app.services.fix.service_proposals import (
    SERVICES_CONSENT_TEXT_VERSION,
    build_services_facts,
    payload_to_change,
    proposal_hash,
)
from app.services.fix.service_validation import validate_services_change
from app.services.google_client import GoogleBusinessProfileClient


def _approved(fix: GmbAuditFix):
    """(before items, approved change) from the row. Both are Content: once cleared, the fix can't be checked."""
    if not fix.before_value or not fix.approved_value:
        raise FixFail("content_expired")
    try:
        return json.loads(fix.before_value), payload_to_change(json.loads(fix.approved_value))
    except (ValueError, KeyError, TypeError):
        raise FixFail("approval_unreadable") from None


def unverifiable_reason(fix: GmbAuditFix) -> str | None:
    """P3.7.1: why this fix's stored record can no longer judge a read-back, or None if it can.

    The strict read-back (decision C) rebuilds the expected list from the stored original list and approved change,
    which are Content and are cleared by the retention sweep (<= 30 days) even while a fix is UNKNOWN or
    ACCEPTED_PENDING_GOOGLE. Without them — or when they no longer agree with the durable hashes recorded at proposal
    and approval — no read-back can be interpreted either way: neither "applied" nor "not applied" may be claimed."""
    if fix.content_cleared_at is not None or not fix.before_value or not fix.approved_value:
        return "content_expired"
    if not fix.before_hash or not fix.approved_value_hash or fix.approved_value_hash != proposal_hash(fix.approved_value):
        return "approval_record_incomplete"
    try:
        before, _ = _approved(fix)
        if not isinstance(before, list) or services_fingerprint(before) != fix.before_hash:
            return "approval_record_incomplete"
    except FixFail as failed:
        return failed.code
    except (ValueError, TypeError, MalformedRead):
        return "approval_unreadable"
    return None


class ServiceItemsFixKind:
    kind = FIX_KIND_SERVICE_ITEMS
    update_mask = GoogleBusinessProfileClient.SERVICE_ITEMS_UPDATE_MASK
    consent_version = SERVICES_CONSENT_TEXT_VERSION  # the P2 description consent never authorises this kind
    rewrite_if_unchanged = False  # decision B
    unchanged_window = timedelta(hours=24)
    mismatch_fails = True  # decision C
    # P3.7.2: approval re-reads Google and requires the list's fingerprint to equal `before_hash`, so the approved
    # base was last observed at `approved_at` (not at proposal time) — used by the superseded-base check.
    base_verified_at_approval = True

    def enabled(self, settings) -> bool:
        return (getattr(settings, "gmb_fix_enabled", None) is True
                and getattr(settings, "gmb_services_fix_enabled", None) is True)

    def value_hash(self, value: str | None) -> str | None:
        return proposal_hash(value)

    async def read(self, google, *, access_token: str, location_resource: str) -> Any:
        return await google.get_location_services(access_token=access_token, location_resource=location_resource)

    def observe(self, raw: Any) -> Observation:
        state = read_state(raw)  # MalformedRead: never interpreted, nothing written
        return Observation(value=state, pending=state.pending)

    def unverifiable(self, fix: GmbAuditFix) -> str | None:
        return unverifiable_reason(fix)

    def match(self, fix: GmbAuditFix, observation: Observation) -> Match:
        before, change = _approved(fix)
        verdict = verify_readback(before, change, observation.value)
        if verdict is Readback.VERIFIED:
            return Match.APPROVED
        if verdict is Readback.UNCHANGED:
            return Match.BEFORE
        return Match.OTHER

    async def validate(self, fix: GmbAuditFix, raw: Any, *, location, context_repo, owner_service_repo, redis=None,
                       read=None, google=None, location_resource: str | None = None, **_) -> PreparedWrite | None:
        # D: the paid plan, immediately before writing.
        try:
            await require_paid_plan(redis, fix.user_id)
        except PlanRequiredException:
            raise FixFail("plan_required") from None
        except EntitlementUnavailableException:
            raise FixRequeue("entitlement_unavailable", timedelta(minutes=2), consume_attempt=False) from None

        before, change = _approved(fix)
        try:
            prepared = prepare_write(raw, expected_fingerprint=fix.before_hash, change=change)
        except WriteRefused as refused:
            if refused.reason in (Refusal.UNREADABLE, Refusal.EDITABILITY_UNKNOWN):
                raise FixRequeue(refused.reason.value, timedelta(minutes=2), consume_attempt=False) from None
            if refused.reason is Refusal.LIST_CHANGED:
                raise FixFail("google_value_changed") from None  # `match` makes this STALE first; defensive
            raise FixFail(refused.reason.value, google_code=refused.detail) from None

        # The same facts as at proposal and approval: a fresh profile read and a fresh categories catalogue.
        state = read_state(raw)
        try:
            profile = await read(lambda t: google.get_location_profile(access_token=t, location_resource=location_resource))
            categories = await read(lambda t: google.get_categories(
                access_token=t, category_names=list(state.category_names), language_code=state.language_code or "en"))
            typed = tuple(a.display_name for a in change.additions if hasattr(a, "display_name"))
            facts = build_services_facts(profile=profile, categories=categories, state=state, typed_names=typed,
                                         context=await context_repo.get_by_location_id(location.id),
                                         owner_services=await owner_service_repo.list_active_for_location(location.id))
        except (FixFail, FixRequeue):
            raise
        except FactsUnavailable:
            raise InputsUnavailable from None
        except Exception as exc:  # noqa: BLE001 - a Google error on these READS: the P2 mapping
            raise classify_google_error(exc) from None
        if not validate_services_change(change, facts).ok:
            return None  # -> FAILED validation_failed
        return prepared

    async def write(self, google, *, access_token: str, location_resource: str, fix: GmbAuditFix,
                    validate_only: bool, prepared: PreparedWrite | None = None, **_) -> Any:
        if not isinstance(prepared, PreparedWrite) or not prepared.items:
            raise FixFail("not_prepared")  # never a write without the checked, merged, complete list
        return await google.patch_location_service_items(access_token=access_token, location_resource=location_resource,
                                                         service_items=prepared.items, validate_only=validate_only)
