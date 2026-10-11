"""GMB-AUDIT-5 Action Center: owner-facing service (`GmbAuditActionService`) and the worker-side sync that turns
one finished audit's findings into actions (`sync_actions_for_audit`).

Actions are created/updated ONLY by the audit worker's post-completion follow-up, once per audit (claimed via
`gmb_audits.followup_at`) — never by an API read, so opening a history page or an audit never creates anything.

Sync rules for one COMPLETED/PARTIAL audit (FAILED audits change nothing), per finding, matched on
(user, location, check_id):
  * FAIL / PARTIAL (severity above INFO) -> no live action: raise one (OPEN, verification PENDING) unless a newer
    audit already verified this check fixed; live action: refresh its catalogue snapshot + last-seen audit, count
    the detection and set verification STILL_DETECTED (the owner's status is never changed by an audit);
  * PASS / NA -> a live action is VERIFIED_FIXED (closes the episode; a later failure raises a new action);
  * UNKNOWN / OBSERVED (not evaluated / not scored) -> nothing changes.
An audit older than what an action has already seen (`last_checked_at`) never moves it backwards. Every audit
applied to an action extends its `expires_at` to that audit's `result_expires_at` — never beyond it.
"""

from __future__ import annotations

import uuid

from app.models.enums import (
    AUDIT_ACTION_DISMISS_REASONS,
    AUDIT_ACTION_TRANSITIONS,
    GmbAuditActionStatus as AS,
    GmbAuditActionVerification as AV,
)
from app.models.gmb_audit import GmbAudit
from app.models.gmb_audit_action import GmbAuditAction
from app.repositories.gmb_audit_action_repository import VIEWS, GmbAuditActionRepository
from sendlo_shared.exceptions import ConflictException, NotFoundException, ValidationException
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.audit_actions")

_DETECTED = ("FAIL", "PARTIAL")
_CLEARED = ("PASS", "NA")


def _conflict(message: str, code: str) -> ConflictException:
    return ConflictException(message, errors=[{"code": code}])


class GmbAuditActionService:
    def __init__(self, *, action_repo: GmbAuditActionRepository) -> None:
        self._actions = action_repo

    async def list(self, *, user_id: uuid.UUID, location_id: uuid.UUID | None, view: str, offset: int,
                   limit: int) -> tuple[list[GmbAuditAction], int]:
        if view not in VIEWS:
            raise ValidationException("Unknown Action Center view", errors=[{"field": "view", "code": "INVALID_VIEW"}])
        return await self._actions.list_owned(user_id=user_id, location_id=location_id, view=view, offset=offset,
                                              limit=limit)

    async def counts(self, *, user_id: uuid.UUID, location_id: uuid.UUID | None) -> dict[str, int]:
        return await self._actions.counts_owned(user_id=user_id, location_id=location_id)

    async def get(self, *, user_id: uuid.UUID, action_id: uuid.UUID) -> GmbAuditAction:
        action = await self._actions.get_owned(action_id=action_id, user_id=user_id)
        if action is None:
            raise NotFoundException("Action not found")
        return action

    async def set_status(self, *, user_id: uuid.UUID, action_id: uuid.UUID, status: str, dismiss_reason: str | None,
                         expected_version: int | None) -> GmbAuditAction:
        if status not in {s.value for s in AS}:
            raise ValidationException("Unknown action status", errors=[{"field": "status", "code": "INVALID_STATUS"}])
        if dismiss_reason is not None and (status != AS.DISMISSED.value or dismiss_reason not in AUDIT_ACTION_DISMISS_REASONS):
            raise ValidationException("dismiss_reason is only allowed when dismissing, and must be a known reason",
                                      errors=[{"field": "dismiss_reason", "code": "INVALID_DISMISS_REASON"}])
        action = await self.get(user_id=user_id, action_id=action_id)
        if action.verification == AV.VERIFIED_FIXED.value:
            raise _conflict("A later audit verified this issue as fixed, so it can no longer be changed",
                            "ACTION_VERIFIED_FIXED")
        if expected_version is not None and expected_version != action.version:
            raise _conflict("This action was changed elsewhere; reload it and try again", "VERSION_CONFLICT")
        if action.status == status:
            return action  # idempotent
        if status not in AUDIT_ACTION_TRANSITIONS[action.status]:
            raise _conflict(f"An action that is {action.status} cannot be moved to {status}", "INVALID_STATUS_TRANSITION")
        ok = await self._actions.set_status(action_id=action.id, user_id=user_id, from_status=action.status,
                                            from_version=action.version, to_status=status, dismiss_reason=dismiss_reason)
        if not ok:
            raise _conflict("This action was changed elsewhere; reload it and try again", "VERSION_CONFLICT")
        logger.info("gmb_audit_action.status_changed", extra={"action_id": str(action.id), "from": action.status, "to": status})
        return await self.get(user_id=user_id, action_id=action_id)


def _snapshot(f: dict) -> dict:
    return {
        "rule_version": str(f.get("rule_version") or "1")[:16],
        "severity": f["severity"],
        "impact_area": f["impact_area"],
        "area": str(f.get("area") or "")[:32],
        "title": str(f.get("title") or "")[:300],
        "recommendation": str(f.get("recommendation") or "")[:2000],
        "sendlo_action": f.get("sendlo_action"),
    }


async def sync_actions_for_audit(actions: GmbAuditActionRepository, audit: GmbAudit) -> dict[str, int]:
    """Apply one finished audit to the Action Center (see module docstring). Returns counters for logging."""
    counts = {"raised": 0, "refreshed": 0, "verified_fixed": 0}
    if audit.status not in ("COMPLETED", "PARTIAL") or not audit.findings or audit.completed_at is None:
        return counts
    when, expires = audit.completed_at, audit.result_expires_at or audit.completed_at
    for f in audit.findings:
        outcome, check_id = f.get("outcome"), f.get("check_id")
        if not check_id or (outcome in _DETECTED and f.get("severity") == "INFO"):
            continue
        if outcome not in _DETECTED and outcome not in _CLEARED:
            continue  # UNKNOWN / OBSERVED: not evaluated -> no change
        live = await actions.lock_live(user_id=audit.user_id, location_id=audit.gmb_location_id, check_id=check_id)
        if live is not None and when < live.last_checked_at:
            continue  # an older audit never moves an action backwards
        if outcome in _CLEARED:
            if live is not None:
                await actions.update_fields(live.id, {
                    "verification": AV.VERIFIED_FIXED.value, "verified_at": when, "verified_by_audit_id": audit.id,
                    "last_checked_at": when, "expires_at": max(live.expires_at, expires),
                })
                counts["verified_fixed"] += 1
            continue
        if live is None:
            verified = await actions.latest_verified_at(user_id=audit.user_id, location_id=audit.gmb_location_id,
                                                        check_id=check_id)
            if verified is not None and verified > when:
                continue  # a newer audit already verified it fixed
            inserted = await actions.insert_live({
                "user_id": audit.user_id, "gmb_location_id": audit.gmb_location_id, "check_id": check_id,
                **_snapshot(f), "last_outcome": outcome,
                "first_audit_id": audit.id, "first_finding_id": f["finding_id"], "first_detected_at": when,
                "last_audit_id": audit.id, "last_finding_id": f["finding_id"], "last_detected_at": when,
                "last_checked_at": when, "times_detected": 1, "status": AS.OPEN.value,
                "verification": AV.PENDING.value, "expires_at": expires,
            })
            counts["raised"] += int(inserted)
            continue
        await actions.update_fields(live.id, {
            **_snapshot(f), "last_outcome": outcome, "last_audit_id": audit.id, "last_finding_id": f["finding_id"],
            "last_detected_at": when, "last_checked_at": when, "times_detected": live.times_detected + 1,
            "verification": AV.STILL_DETECTED.value, "expires_at": max(live.expires_at, expires),
        })
        counts["refreshed"] += 1
    return counts
