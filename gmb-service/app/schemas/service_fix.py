"""GMB-AUTOFIX P3.5 API shapes for services (`SERVICE_ITEMS`) fixes.

A services fix is never shown as description text: `values` and `proposed_value_hash` are always null for it, and
its content is the structured `services` block — Google's current rows (position, kind, name, category,
description, whether a price is shown; never a raw Google item) and the proposed additions and description fills.
Content follows the same window as P2 (`content_available`); the fingerprint, hashes and status history stay.

`lifecycle` states what the owner can rely on. An APPROVED services fix is `approved_not_sent`: approval records
consent only, nothing has been sent to Google, and nothing is scheduled to be sent until services execution exists.
"""

from __future__ import annotations

import json
import unicodedata
from datetime import datetime, timezone

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.gmb_audit_fix import (
    ACCEPTED_PENDING_GOOGLE,
    APPLIED,
    APPROVED,
    CANCELLED,
    EXECUTING,
    EXPIRED,
    FAILED,
    GENERATING,
    PROPOSED,
    REJECTED,
    REVERTED_BY_GOOGLE,
    STALE,
    SUPERSEDED,
    TERMINAL_STATUSES,
    UNKNOWN,
    GmbAuditFix,
)
from app.services.fix.service_merge import MAX_NEW_SERVICES
from app.services.fix.service_proposals import (
    SERVICES_CONSENT_TEXT,
    SERVICES_CONSENT_TEXT_VERSION,
    CatalogueChoice,
    CustomChoice,
    Describe,
    FillChoice,
    ServicesSelection,
    current_rows,
    proposal_hash,
)
from app.services.fix.service_validation import CUSTOM_DESCRIPTION_MAX, MESSAGES, NAME_MAX, STRUCTURED_DESCRIPTION_MAX


# =========================================================================================== requests
def _owner_text(value: str) -> str:
    """Owner input in the form the validator judges: NFC, surrounding whitespace removed. Never truncated."""
    return unicodedata.normalize("NFC", value).strip()


class ServiceDescriptionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: str = Field(pattern="^(OWNER|AI|NONE)$")
    text: str | None = Field(default=None, max_length=2000)

    @model_validator(mode="after")
    def _text_matches_mode(self):
        if (self.mode == "OWNER") != (self.text is not None):
            raise ValueError("text is required for OWNER and not allowed for AI or NONE")
        return self

    def value(self):
        return _owner_text(self.text) if self.mode == "OWNER" else Describe.AI if self.mode == "AI" else None


_NO_DESCRIPTION = {"mode": "NONE"}


class CatalogueChoiceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    service_type_id: str = Field(min_length=1, max_length=200)
    description: ServiceDescriptionIn = Field(default_factory=lambda: ServiceDescriptionIn(**_NO_DESCRIPTION))


class CustomChoiceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str = Field(min_length=1, max_length=500)
    category: str = Field(min_length=1, max_length=200)
    category_confirmed: bool
    description: ServiceDescriptionIn = Field(default_factory=lambda: ServiceDescriptionIn(**_NO_DESCRIPTION))


class FillChoiceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    index: int = Field(ge=0, le=999)
    description: ServiceDescriptionIn

    @model_validator(mode="after")
    def _needs_a_description(self):
        if self.description.mode == "NONE":
            raise ValueError("a description to add needs OWNER text or AI")
        return self


class ServicesFixCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_fingerprint: str = Field(pattern="^[0-9a-f]{64}$")
    catalogue: list[CatalogueChoiceIn] = Field(default_factory=list, max_length=50)
    custom: list[CustomChoiceIn] = Field(default_factory=list, max_length=50)
    fills: list[FillChoiceIn] = Field(default_factory=list, max_length=50)

    def to_selection(self) -> ServicesSelection:
        return ServicesSelection(
            base_fingerprint=self.base_fingerprint,
            catalogue=tuple(CatalogueChoice(c.service_type_id.strip(), c.description.value()) for c in self.catalogue),
            custom=tuple(CustomChoice(_owner_text(c.display_name), c.category.strip(), c.category_confirmed,
                                      c.description.value()) for c in self.custom),
            fills=tuple(FillChoice(f.index, f.description.value()) for f in self.fills),
        )


class ServicesFixApproveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int | None = None
    approved_fingerprint: str | None = Field(default=None, max_length=64)
    proposal_hash: str | None = Field(default=None, max_length=64)
    consent: bool | None = None


# =========================================================================================== responses
_LIFECYCLE = {
    GENERATING: "generating",
    APPROVED: "approved_not_sent",
    EXECUTING: "sending",
    UNKNOWN: "outcome_unknown",
    ACCEPTED_PENDING_GOOGLE: "pending_google_review",
    APPLIED: "applied",
    STALE: "stale",
    FAILED: "failed",
    REJECTED: "rejected",
    CANCELLED: "cancelled",
    EXPIRED: "expired",
    SUPERSEDED: "superseded",
    REVERTED_BY_GOOGLE: "reverted_by_google",
}


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _loads(stored: str | None):
    try:
        return json.loads(stored) if isinstance(stored, str) else None
    except ValueError:
        return None


def services_fix_dict(fix: GmbAuditFix, *, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    available = fix.content_cleared_at is None and fix.content_expires_at > now
    expired_proposal = fix.status == PROPOSED and fix.proposal_expires_at is not None and fix.proposal_expires_at <= now
    can_approve = fix.status == PROPOSED and available and not expired_proposal
    lifecycle = ("pending_approval" if can_approve else "expired" if fix.status == PROPOSED
                 else _LIFECYCLE.get(fix.status, fix.status.lower()))

    services = None
    if available:
        current, payload = _loads(fix.before_value), _loads(fix.proposed_value)
        services = {
            "base_fingerprint": fix.before_hash,  # echo as `approved_fingerprint` when approving
            "current": current_rows(current, {}) if isinstance(current, list) else None,
            "proposed": {key: payload.get(key, []) for key in ("additions", "fills", "unfilled", "undescribed")}
            if isinstance(payload, dict) else None,
            "proposal_hash": proposal_hash(fix.proposed_value),  # echo as `proposal_hash` when approving
        }
    return {
        "id": str(fix.id),
        "action_id": str(fix.action_id) if fix.action_id else None,
        "location_id": str(fix.gmb_location_id),
        "check_id": fix.check_id,
        "fix_kind": fix.fix_kind,
        "status": fix.status,
        "lifecycle": lifecycle,
        "version": fix.version,
        "is_terminal": fix.status in TERMINAL_STATUSES,
        "proposal_source": fix.proposal_source,
        "owner_edited": bool(fix.owner_edited),
        "content_available": available,
        "values": None,  # never rendered as description text
        "proposed_value_hash": None,  # the description approval can't be used for a services fix
        "services": services,
        "limits": {"max_new_services": MAX_NEW_SERVICES, "custom_name": NAME_MAX,
                   "structured_description": STRUCTURED_DESCRIPTION_MAX, "custom_description": CUSTOM_DESCRIPTION_MAX},
        "consent": {"version": SERVICES_CONSENT_TEXT_VERSION, "text": SERVICES_CONSENT_TEXT} if can_approve else None,
        "validation": [{"code": c, "message": MESSAGES.get(c, c)} for c in (fix.validation_codes or [])],
        "ai": {"provider": fix.ai_provider, "model": fix.ai_model} if fix.proposal_source == "AI" else None,
        "approval": {"approved_at": _iso(fix.approved_at), "consent_text_version": fix.consent_text_version}
        if fix.approved_at else None,
        "execution": {
            "scheduled": fix.next_attempt_at is not None,
            "sent_to_google": fix.google_request_started_at is not None,
            "attempt_count": fix.attempt_count,
            "failure_code": fix.failure_code,
            "applied_at": _iso(fix.applied_at),
        },
        "allowed": {
            "edit": False,
            "approve": can_approve,
            "reject": fix.status in (PROPOSED, STALE),
            "cancel": fix.status in (PROPOSED, APPROVED, STALE),
            "retry": False,
            "regenerate": False,
        },
        "in_progress": fix.status in (GENERATING, EXECUTING, UNKNOWN, ACCEPTED_PENDING_GOOGLE),
        "proposal_expires_at": _iso(fix.proposal_expires_at),
        "proposal_expired": expired_proposal,
        "content_expires_at": _iso(fix.content_expires_at),
        "created_at": _iso(fix.created_at),
        "updated_at": _iso(fix.updated_at),
        "completed_at": _iso(fix.completed_at),
    }
