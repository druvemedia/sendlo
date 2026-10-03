"""GMB-12H-2: schemas for `/gmb/locations/{id}/automation/posts*` — consented
auto-approval of recurring-series Local Posts. Entirely separate from the reply
automation schemas (`automation_settings.py` / `automation_consent.py`), whose
contract is unchanged.

`POST_CONSENT_TEXT_VERSION` is the single source of truth for the current post
consent text: a grant must acknowledge exactly this string, and a consent that
acknowledged an older version no longer authorizes automation.
"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

POST_CONSENT_TEXT_VERSION = "gmb-post-automation-consent-2026-10-03-v1"


class GrantPostAutomationConsentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    consent_text_version: str = Field(min_length=1, max_length=64)


class SetPostAutomationModeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    post_mode: Literal["APPROVAL_REQUIRED", "AUTO_SERIES"]


class PostAutomationConsentResponse(BaseModel):
    """Safe metadata only."""

    granted_at: datetime
    granted_by_user_id: UUID
    consent_text_version: str
    revoked_at: datetime | None
    revoked_by_user_id: UUID | None

    model_config = ConfigDict(from_attributes=True)


class PostAutomationResponse(BaseModel):
    gmb_location_id: UUID
    # What the owner set (APPROVAL_REQUIRED | AUTO_SERIES).
    post_mode: str
    # What actually applies right now: AUTO_SERIES only when the owner set it,
    # the location automation is ENABLED, the consent is active and current, and
    # the feature is enabled for this deployment.
    effective_post_mode: str
    feature_enabled: bool
    automation_status: str
    post_automation_consent: PostAutomationConsentResponse | None = None
    current_post_consent_text_version: str = POST_CONSENT_TEXT_VERSION
