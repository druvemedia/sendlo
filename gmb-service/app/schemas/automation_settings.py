"""Request/response schemas for `GET/PUT /gmb/locations/{id}/automation`,
plus GMB-9D's `reply_mode`/`automation_consent` additions to the response.

GMB-9D: `AutomationSettingsUpdateRequest` deliberately has NO `reply_mode`
field. That, combined with `model_config = {"extra": "forbid"}` below
(unchanged), IS the entire mechanism by which "the existing PUT must no
longer be a path to AUTO_4_5" holds — a request body containing
`reply_mode` (any value, including `AUTO_4_5`) is rejected by Pydantic's
own existing validation before this schema's data ever reaches the
service layer, the same "existing validation/error convention" every
other unknown field on this request already gets. Granting `AUTO_4_5`
happens ONLY through the dedicated `POST .../automation/consent` endpoint
— see `app/schemas/automation_consent.py`.
"""

from uuid import UUID

from pydantic import BaseModel

from app.models.enums import AutomationStatus
from app.schemas.automation_consent import CONSENT_TEXT_VERSION, AutomationConsentResponse


class AutomationSettingsUpdateRequest(BaseModel):
    model_config = {"extra": "forbid"}

    status: AutomationStatus = AutomationStatus.AUTOMATION_ENABLED
    # Product default: 3-5 stars AUTO, 1-2 stars flagged — see the approved
    # architecture, §E. Callers may configure a different range, but the
    # default here (not just the DB column default) keeps a bare PUT with
    # only `status` set from silently reopening all five ratings to AUTO.
    auto_reply_min_rating: int = 3
    auto_reply_max_rating: int = 5


class AutomationSettingsResponse(BaseModel):
    gmb_location_id: UUID
    status: AutomationStatus
    auto_reply_min_rating: int
    auto_reply_max_rating: int
    # GMB-9D additions below. `reply_mode` is a plain string (not
    # `GmbReplyMode`-typed), same convention as `origin`/`approved_by` on
    # `GmbReplyResponse` — see that enum's own docstring for why. Never
    # inferred from `status`/OAuth/anything else — always the row's own
    # persisted value. `automation_consent` is `None` whenever no consent
    # has ever been granted, or the most recent one was revoked and never
    # re-granted — see `GmbReplyAutomationConsentRepository.get_current`.
    reply_mode: str
    automation_consent: AutomationConsentResponse | None = None
    # GMB-9H: the CURRENTLY REQUIRED consent-text version — always the
    # live `CONSENT_TEXT_VERSION` constant (the exact same value
    # `GmbReplyConsentService.grant` checks a submission against), so a
    # frontend can discover it before ever attempting a first grant.
    #
    # Deliberately NOT the same thing as `automation_consent
    # .consent_text_version` above: that field is a FROZEN historical
    # record of whatever version THAT PARTICULAR grant acknowledged at
    # the time it was made (never changes after the fact, even if this
    # constant is later bumped); this field is always the live, current
    # value, for every location, every response, whether or not any
    # consent has ever been granted. The two fields coincidentally read
    # the same only for a location whose most recent grant happened to
    # use the still-current version.
    #
    # A plain field default (not injected per-request) is correct and
    # sufficient here: this is a single source of truth (the same
    # imported constant, never a duplicated copy — see
    # `app/schemas/automation_consent.py::CONSENT_TEXT_VERSION`'s own
    # docstring) that changes only on a code deploy, never per-request,
    # so it needs no DB column and no extra query.
    current_consent_text_version: str = CONSENT_TEXT_VERSION

    model_config = {"from_attributes": True}
