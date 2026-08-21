"""Request/response schemas for `GET/PUT /gmb/locations/{id}/automation`."""

from uuid import UUID

from pydantic import BaseModel

from app.models.enums import AutomationStatus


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

    model_config = {"from_attributes": True}
