"""Request/response schemas for GMB-9D's dedicated consent endpoints
(`POST /gmb/locations/{id}/automation/consent`, `.../consent/revoke`).

`CONSENT_TEXT_VERSION` is the single source of truth for what "the current
consent text" means — `GmbReplyConsentService.grant` rejects a grant
request unless `consent_text_version` matches this exact string, so a
stale client cannot silently acknowledge an out-of-date version. A future
change to the consent wording bumps this constant; every consent already
granted keeps its own `consent_text_version`, untouched (see
`GmbReplyAutomationConsent.consent_text_version`'s own docstring).
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

CONSENT_TEXT_VERSION = "gmb-reply-automation-consent-2026-09-21-v1"


class GrantAutomationConsentRequest(BaseModel):
    model_config = {"extra": "forbid"}

    # Required, not defaulted — the caller must explicitly state which
    # version of the consent text they are acknowledging (see
    # `CONSENT_TEXT_VERSION`'s own docstring for why this is checked, not
    # merely recorded).
    consent_text_version: str = Field(min_length=1)


class AutomationConsentResponse(BaseModel):
    """Safe metadata only — never a secret, never an internal-only column.
    `mode`/`min_rating` are deliberately NOT exposed here: the only mode a
    consent can have in this phase is implied by its existence at all
    (`AUTO_4_5`), so repeating it back adds nothing a client needs.
    """

    granted_at: datetime
    granted_by_user_id: UUID
    effective_from: datetime
    revoked_at: datetime | None
    # GMB-9H: symmetric with `granted_by_user_id` above — already stored
    # and correctly populated by `GmbReplyConsentService.revoke` (see that
    # method's own docstring), just not previously serialized here. `null`
    # until revoked, same convention as `revoked_at`. This project's
    # consent ownership stays single-owner-per-location (see
    # `GmbReplyConsentService._owned_location_id`) — this field is not,
    # and does not introduce, multi-user collaboration; it is exposed
    # purely because it is already part of the owned consent record.
    revoked_by_user_id: UUID | None
    consent_text_version: str

    model_config = {"from_attributes": True}
