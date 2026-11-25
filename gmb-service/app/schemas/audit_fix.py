"""GMB-AUTOFIX-P2 API shapes for business-description fixes.

Values (current Google description, proposal, approved text) are shown only while their content window is open:
`content_available` is false and `values` null as soon as `content_expires_at` passes, even before the sweep
clears the columns. Hashes and status history stay. No Google resource names, tokens or account identifiers.
"""

from __future__ import annotations

from datetime import datetime, timezone

from pydantic import BaseModel, ConfigDict, Field

from app.models.gmb_audit_fix import (
    ACCEPTED_PENDING_GOOGLE,
    APPROVED,
    EXECUTING,
    FAILED,
    FIX_KIND_SERVICE_ITEMS,
    GENERATING,
    PROPOSED,
    STALE,
    TERMINAL_STATUSES,
    UNKNOWN,
    GmbAuditFix,
)
from app.services.fix.description import MAX_LENGTH, MESSAGES, content_hash
from app.services.fix.service import RETRYABLE_FAILURES, Quota


class FixCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str = Field(pattern="^(AI|OWNER)$")
    text: str | None = Field(default=None, max_length=5000)


class FixEditRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(max_length=5000)
    expected_version: int | None = None


class FixApproveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int | None = None
    approved_value_hash: str | None = Field(default=None, max_length=64)
    consent: bool | None = None


class FixVersionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int | None = None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def content_available(fix: GmbAuditFix, now: datetime) -> bool:
    return fix.content_cleared_at is None and fix.content_expires_at > now


def fix_dict(fix: GmbAuditFix, *, now: datetime | None = None) -> dict:
    if fix.fix_kind == FIX_KIND_SERVICE_ITEMS:
        # GMB-AUTOFIX P3.5: a services fix has its own shape and is never rendered as description text.
        from app.schemas.service_fix import services_fix_dict

        return services_fix_dict(fix, now=now)
    now = now or datetime.now(timezone.utc)
    available = content_available(fix, now)
    expired_proposal = fix.status == PROPOSED and fix.proposal_expires_at is not None and fix.proposal_expires_at <= now
    can_approve = fix.status == PROPOSED and available and not expired_proposal
    return {
        "id": str(fix.id),
        "action_id": str(fix.action_id) if fix.action_id else None,
        "location_id": str(fix.gmb_location_id),
        "check_id": fix.check_id,
        "fix_kind": fix.fix_kind,
        "status": fix.status,
        "version": fix.version,
        "is_terminal": fix.status in TERMINAL_STATUSES,
        "proposal_source": fix.proposal_source,
        "owner_edited": bool(fix.owner_edited),
        "content_available": available,
        "values": {
            "current": fix.before_value,
            "proposed": fix.proposed_value,
            "approved": fix.approved_value,
        } if available else None,
        # Echo this back as `approved_value_hash` when approving: it binds the consent to the exact text shown.
        "proposed_value_hash": content_hash(fix.proposed_value) if available and fix.proposed_value else None,
        "max_length": MAX_LENGTH,
        "validation": [{"code": c, "message": MESSAGES.get(c, c)} for c in (fix.validation_codes or [])],
        "ai": {"provider": fix.ai_provider, "model": fix.ai_model} if fix.proposal_source == "AI" else None,
        "approval": {"approved_at": _iso(fix.approved_at), "consent_text_version": fix.consent_text_version}
        if fix.approved_at else None,
        "execution": {
            "attempt_count": fix.attempt_count,
            "next_attempt_at": _iso(fix.next_attempt_at),
            "write_started": fix.google_request_started_at is not None,
            "failure_code": fix.failure_code,
            "failure_retryable": bool(fix.failure_retryable),
            "google_result_code": fix.google_result_code,
            "applied_at": _iso(fix.applied_at),
            "readback_checked_at": _iso(fix.readback_checked_at),
            "pending_recheck_until": _iso(fix.pending_recheck_until),
        },
        "allowed": {
            "edit": can_approve,
            "approve": can_approve,
            "reject": fix.status in (PROPOSED, STALE),
            "cancel": fix.status in (PROPOSED, APPROVED, STALE),
            "retry": fix.status == FAILED and fix.approved_at is not None and bool(fix.failure_retryable)
            and fix.failure_code in RETRYABLE_FAILURES and available,
            "regenerate": fix.status in (PROPOSED, STALE) or (fix.status == FAILED and fix.approved_at is None),
        },
        "in_progress": fix.status in (GENERATING, APPROVED, EXECUTING, UNKNOWN, ACCEPTED_PENDING_GOOGLE),
        "proposal_expires_at": _iso(fix.proposal_expires_at),
        "proposal_expired": expired_proposal,
        "content_expires_at": _iso(fix.content_expires_at),
        "created_at": _iso(fix.created_at),
        "updated_at": _iso(fix.updated_at),
        "completed_at": _iso(fix.completed_at),
    }


def quota_dict(quota: Quota) -> dict:
    return quota.as_dict()
