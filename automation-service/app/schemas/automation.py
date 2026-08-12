"""Request/response schemas for `/automation/*`.

Pure shape/length validation lives here (Pydantic `Field` constraints);
cross-field business validation (regex compileability, normalization) lives
in `AutomationService` — see that module's docstring for why.
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

from app.models.enums import MatchType


class AutomationCreateRequest(BaseModel):
    instagram_account_id: UUID
    # Required for every match_type except ANY_COMMENT, which defaults to a
    # display label ("Any comment") when omitted — see
    # AutomationService._validate_and_normalize_keyword. Every other
    # match_type still requires a non-empty keyword; that's enforced in the
    # service layer (empty string still validated), not by a stricter
    # Pydantic constraint here, since the requirement is conditional on
    # match_type.
    keyword: str | None = Field(default=None, min_length=1, max_length=100)
    match_type: MatchType = MatchType.CONTAINS
    message_template: str = Field(min_length=1, max_length=4000)
    link: str | None = Field(default=None, max_length=2048)
    # instagram-service's CreatorMedia.platform_media_id (the frontend already
    # has this in hand from GET /accounts/{id}/media — no backend
    # cross-service call needed). Presence implies media_scope=SPECIFIC_MEDIA;
    # omitting it keeps today's ALL_MEDIA behavior. Not a client-facing enum.
    instagram_media_id: str | None = Field(default=None, max_length=255)
    priority: int = 0
    cooldown_seconds: int = Field(default=0, ge=0)
    max_triggers_per_user: int | None = Field(default=None, ge=1)
    dry_run: bool = False


class AutomationUpdateRequest(BaseModel):
    """All fields optional — only ones the client actually sent are changed.

    The route handler uses `model_dump(exclude_unset=True)` so `link=null`
    (explicitly clear it) and omitting `link` entirely (leave it untouched)
    are distinguishable — both would otherwise collapse to the same `None`
    default. See `AutomationService.update_automation`, whose `link`/
    `max_triggers_per_user` parameters default to `...` (Ellipsis) for
    exactly this "not provided at all" case.
    """

    keyword: str | None = Field(default=None, min_length=1, max_length=100)
    match_type: MatchType | None = None
    message_template: str | None = Field(default=None, min_length=1, max_length=4000)
    link: str | None = None
    instagram_media_id: str | None = Field(default=None, max_length=255)
    priority: int | None = None
    cooldown_seconds: int | None = Field(default=None, ge=0)
    max_triggers_per_user: int | None = Field(default=None, ge=1)
    dry_run: bool | None = None
    enabled: bool | None = None

    model_config = {"extra": "forbid"}


class AutomationResponse(BaseModel):
    id: UUID
    user_id: UUID
    instagram_account_id: UUID
    trigger_type: str
    keyword: str
    match_type: str
    message_template: str
    link: str | None
    instagram_media_id: str | None
    media_scope: str
    enabled: bool
    priority: int
    cooldown_seconds: int
    max_triggers_per_user: int | None
    dry_run: bool
    # Follow to Get Link: read-only, derived from the published workflow's
    # step set — see Automation.follow_gate_enabled's docstring. Absent
    # from AutomationCreateRequest/AutomationUpdateRequest on purpose; a
    # creator can't set this directly, only by publishing/republishing a
    # workflow with (or without) an active FOLLOW_GATE step.
    follow_gate_enabled: bool
    version: int
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}
